import shutil
import json
from collections import Counter
from pathlib import Path

import pytest
from erclient.er_errors import (
    ERClientException,
    ERClientNotFound,  # noqa: F401  (documents the 404 path)
)

from er_smart_sync.bundle import load_bundle
from er_smart_sync.er_patrol_api import ERPatrolAPI
from er_smart_sync.import_ledger import ImportLedger
from er_smart_sync.patrol_ids import namespace
from er_smart_sync.patrol_import import ImportOptions, run_import, select_patrols
from er_smart_sync.preflight import check_event_types, run_preflight

FIXTURE = Path(__file__).parent / "fixtures" / "smart_demo_bundle"
ENDPOINT = "https://site.pamdas.org/api/v1.0"


class FakeAPI:
    """A site that holds what was written; reads see earlier writes."""

    def __init__(
        self, b, *, inactive=(), event_types=None, collection="incident_collection"
    ):
        self.b = b
        members = sorted(b.member_uuids())
        self.subjects = [
            {
                "id": f"s{i}",
                "name": m,
                "is_active": m not in inactive,
                "additional": {"smart_member_id": m},
            }
            for i, m in enumerate(members)
        ]
        self.patrols, self.events, self.sources = {}, {}, {}
        self.observations, self.files, self.calls = [], [], Counter()
        self.patches = []
        self.patches_subjects = []
        self.collection = collection
        self.event_types = event_types
        self.fail_patrol = None
        self.reject_event = None
        self.log = []  # the write calls, in order
        self.fail_patch_after = None   # patch_event raises once this many have succeeded
        self.fail_assign_once = False

    # reads (the preflight in these tests runs check_event_types only)
    def list_subjects(self):
        return self.subjects

    def get_patrol_config(self):
        teams = [
            {
                "id": f"t-{r.uuid[:8]}",
                "display": r.name,
                "value": r.name,
                "is_active": True,
            }
            for r in __import__(
                "er_smart_sync.smart_to_er_patrol_schema", fromlist=["x"]
            ).build_team_requirements(self.b)
        ]
        return {"members": [{"id": "g"}], "teams": teams}

    def list_event_types(self, version="v2"):
        if self.event_types is not None:
            return self.event_types
        return [
            {
                "value": f"smart-ca-import_{h.strip('.').replace('.', '_')}",
                "is_active": True,
                "category": "c",
            }
            for h in self.b.observed_category_hkeys()
        ]

    # import reads/writes
    def collection_event_type(self):
        return self.collection

    @staticmethod
    def event_ids_of(patrol):
        return ERPatrolAPI.event_ids_of(patrol)

    def get_patrol(self, i):
        self.calls["get_patrol"] += 1
        p = self.patrols.get(i)
        if p is None:
            return None
        segs = [
            {
                **s,
                "events": [
                    {"id": e["id"]}
                    for e in self.events.values()
                    if s["id"] in e.get("patrol_segments", [])
                ],
            }
            for s in p.get("patrol_segments", [])
        ]
        return {**p, "patrol_segments": segs}

    def create_patrol(self, p):
        if self.fail_patrol and p["title"] == self.fail_patrol:
            raise RuntimeError("boom")
        self.calls["create_patrol"] += 1
        self.patrols[p["id"]] = p
        return p

    def patch_patrol(self, i, p):
        self.calls["patch_patrol"] += 1
        self.patches.append(p)
        return p

    def get_event(self, i):
        self.calls["get_event"] += 1
        return self.events.get(i)

    def patch_event(self, i, p):
        if self.fail_patch_after is not None and self.calls["patch_event"] >= self.fail_patch_after:
            raise RuntimeError("patch boom")
        self.calls["patch_event"] += 1
        self.events[i] = {**self.events[i], **p}
        return self.events[i]

    def create_event(self, e):
        assert "end_time" not in e
        if e["id"] in self.events:  # das answers a duplicate id with a 500
            raise ERClientException("x\n\t 500 from ER. Message: duplicate key")
        self.calls["create_event"] += 1
        self.events[e["id"]] = e
        return e

    def create_events(self, batch):
        self.calls["create_events"] += 1
        self.log.append("create_events")
        if any(e["id"] in self.events for e in batch):
            raise ERClientException("x\n\t 500 from ER. Message: duplicate key")
        if self.reject_event and any(e["id"] == self.reject_event for e in batch):
            raise ERClientException("x\n\t 400 from ER. Message: invalid")
        for e in batch:  # atomic: validated above, written here
            assert "end_time" not in e
            self.calls["create_event"] += 1
            self.events[e["id"]] = e
        return list(batch)

    def attach_file(self, event_id, filepath, comment=""):
        self.files.append((event_id, filepath))
        self.events[event_id].setdefault("files", []).append(
            {"filename": Path(filepath).name}
        )

    def patch_subject(self, sid, payload):
        self.calls["patch_subject"] += 1
        self.patches_subjects.append((sid, payload))
        for s in self.subjects:
            if s["id"] == sid:
                s.update(payload)

    def ensure_source_provider(self, key, display):
        pass  # get-or-create

    def get_source(self, mid):
        self.calls["get_source"] += 1
        return self.sources.get(mid)

    def create_source(self, p):
        self.calls["create_source"] += 1
        self.sources[p["manufacturer_id"]] = {"id": f"src-{p['manufacturer_id']}", **p}
        return self.sources[p["manufacturer_id"]]

    def assign_source(self, *a):
        if self.fail_assign_once:
            self.fail_assign_once = False
            raise ERClientException("assign failed")
        self.calls["assign"] += 1
        self.log.append("assign")

    def post_observations(self, batch):
        self.log.append("post_observations")
        new = [
            o
            for o in batch
            if (o["source"], o["recorded_at"])
            not in {(x["source"], x["recorded_at"]) for x in self.observations}
        ]
        self.observations += new
        return bool(new)


def _run(api, b, tmp_path, progress=None, stop=None, **kw):
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    report = run_preflight(api, b, checks=[check_event_types])
    return run_import(
        api,
        b,
        endpoint=ENDPOINT,
        ledger=led,
        opts=ImportOptions(timezone="Africa/Libreville", **kw),
        ns=namespace(ENDPOINT, b.ca_uuid),
        importer_version="t",
        report=report,
        progress=progress,
        stop=stop,
    )


def test_full_import_then_rerun_writes_nothing(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and len(r.imported) == 5 and not r.failed
    assert len(api.patrols) == 5
    assert api.calls["create_event"] == 141 + 18  # observations + collections
    tracked = {t["leg_uuid"] for t in b.tracks}
    leaders = {
        next(m["employee_uuid"] for m in leg["members"] if m["leader"])
        for p in b.patrols
        for leg in p["legs"]
        if leg["uuid"] in tracked
    }
    assert api.observations and api.calls["create_source"] == len(leaders)
    writes = sum(api.calls.values())
    r2 = _run(api, b, tmp_path)
    assert r2.exit_code == 0 and sum(api.calls.values()) == writes


def test_track_sources_are_looked_up_once_per_leader(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    tracked = {t["leg_uuid"] for t in b.tracks}
    leaders = {
        next(m["employee_uuid"] for m in leg["members"] if m["leader"])
        for p in b.patrols
        for leg in p["legs"]
        if leg["uuid"] in tracked
    }
    # one lookup per distinct leader for the whole run, not one per patrol
    assert api.calls["get_source"] == len(leaders)
    assert api.calls["create_source"] == len(leaders)


def test_half_finished_events_are_completed_without_duplicates(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path, skip_tracks=True)
    first = next(iter(api.events))
    del api.events[first]
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    for p in b.patrols:
        led._site["patrols"][p["uuid"]]["stages"] = ["patrol"]  # crash after patrol
    led._save()
    before = api.calls["create_event"]
    _run(api, b, tmp_path, skip_tracks=True)
    assert api.calls["create_event"] == before + 1  # only the missing one


def test_a_rerun_retires_members_a_previous_run_left_active(tmp_path):
    b = load_bundle(FIXTURE)
    m = sorted(b.member_uuids())[0]
    api = FakeAPI(b, inactive={m})
    _run(api, b, tmp_path)
    s = next(s for s in api.subjects if s["additional"]["smart_member_id"] == m)
    # the previous run's retirement failed: the member is still active and
    # the ledger is the only record that it must be retired
    s["is_active"] = True
    ImportLedger(tmp_path / "ledger.json", "site|ca").set_reactivated([s["id"]])
    r = _run(api, b, tmp_path)
    assert r.counts["already_imported"] == 5
    assert s["is_active"] is False
    assert ImportLedger(tmp_path / "ledger.json", "site|ca").reactivated() == []


def test_retired_members_are_reactivated_then_retired(tmp_path):
    b = load_bundle(FIXTURE)
    m = sorted(b.member_uuids())[0]
    api = FakeAPI(b, inactive={m})
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0
    s = next(s for s in api.subjects if s["additional"]["smart_member_id"] == m)
    assert s["is_active"] is False and api.calls["patch_subject"] == 2
    assert ImportLedger(tmp_path / "ledger.json", "site|ca").reactivated() == []


def test_one_failing_patrol_does_not_stop_the_others(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    api.fail_patrol = "SMART_000003"
    r = _run(api, b, tmp_path)
    assert r.exit_code == 1 and len(r.imported) == 4
    (reason,) = r.failed.values()
    assert "boom" in reason


def test_existing_patrol_missing_a_segment_fails_with_a_fix(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path, skip_events=True, skip_tracks=True)
    pid = next(i for i, p in api.patrols.items() if p["title"] == "SMART_000005")
    api.patrols[pid] = dict(
        api.patrols[pid], patrol_segments=api.patrols[pid]["patrol_segments"][:1]
    )
    (tmp_path / "ledger.json").unlink()
    r = _run(api, b, tmp_path, skip_events=True, skip_tracks=True)
    p5 = next(p["uuid"] for p in b.patrols if p["id"] == "SMART_000005")
    assert list(r.failed) == [p5] and "delete" in r.failed[p5].lower()


def test_missing_attachment_file_is_counted_not_fatal(tmp_path):
    b = load_bundle(FIXTURE)  # the fixture ships no attachment files
    r = _run(FakeAPI(b), b, tmp_path, skip_tracks=True)
    assert r.exit_code == 0 and r.counts["attachments_missing"] == 1


def test_empty_attachment_file_is_counted_not_fatal(tmp_path):
    bundle_dir = tmp_path / "bundle"
    shutil.copytree(FIXTURE, bundle_dir)
    b = load_bundle(bundle_dir)
    (a,) = [
        a
        for p in b.patrols
        for leg in p["legs"]
        for w in leg["waypoints"]
        for a in w["attachments"]
    ]
    empty = bundle_dir / a["path"]
    empty.parent.mkdir(parents=True)
    empty.write_bytes(b"")  # SMART kept a zero-length photo; ER rejects an empty upload
    api = FakeAPI(b)
    r = _run(api, b, tmp_path, skip_tracks=True)
    assert r.exit_code == 0 and not r.failed
    assert r.counts["attachments_empty"] == 1 and api.files == []


def test_track_points_are_posted_before_the_source_is_assigned(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path, skip_events=True)
    seq = [c for c in api.log if c in ("post_observations", "assign")]
    assert seq[0] == "post_observations" and seq[-1] == "assign"
    assert all(
        seq[i - 1] == "post_observations" for i, c in enumerate(seq) if c == "assign"
    )


def test_a_failed_assignment_reruns_the_points_then_assigns(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    api.fail_assign_once = True
    r = _run(api, b, tmp_path, skip_events=True)
    (failed,) = r.failed
    r2 = _run(api, b, tmp_path, skip_events=True)
    assert not r2.failed
    keys = [(o["source"], o["recorded_at"]) for o in api.observations]
    assert len(keys) == len(set(keys))
    assert "tracks" in ImportLedger(tmp_path / "ledger.json", "site|ca").stages(failed)
    assert api.log[-1] == "assign"


def test_blocking_preflight_stops_unless_allowed(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b, event_types=[])
    r = _run(api, b, tmp_path)
    assert r.stopped and r.exit_code == 2 and not api.patrols
    r = _run(api, b, tmp_path, allow_blocking=True)
    assert r.skipped and all("event_types" in v for v in r.skipped.values())


def test_selection_filters():
    from datetime import date

    b = load_bundle(FIXTURE)
    assert [
        p["id"] for p in select_patrols(b, ImportOptions(patrols=("SMART_000004",)))
    ] == ["SMART_000004"]
    assert len(select_patrols(b, ImportOptions(limit=2))) == 2
    since = select_patrols(b, ImportOptions(since=date(2099, 1, 1)))
    assert since == []


def test_setup_failure_still_retires_reactivated_members(tmp_path):
    b = load_bundle(FIXTURE)
    m = sorted(b.member_uuids())[0]
    api = FakeAPI(b, inactive={m})

    def broken(key, display):
        raise RuntimeError("provider refused")

    api.ensure_source_provider = broken
    with pytest.raises(RuntimeError):
        _run(api, b, tmp_path)
    s = next(s for s in api.subjects if s["additional"]["smart_member_id"] == m)
    assert s["is_active"] is False
    assert ImportLedger(tmp_path / "ledger.json", "site|ca").reactivated() == []


def test_attachment_not_posted_twice_without_the_ledger(tmp_path):
    """The event's own file list, not just the ledger, guards attachments."""
    import shutil

    shutil.copytree(FIXTURE, tmp_path / "b")
    b0 = load_bundle(tmp_path / "b")
    w = next(
        w
        for p in b0.patrols
        for leg in p["legs"]
        for w in leg["waypoints"]
        if w["attachments"]
    )
    a = w["attachments"][0]
    (tmp_path / "b" / a["path"]).parent.mkdir(parents=True)
    (tmp_path / "b" / a["path"]).write_bytes(b"jpg")
    b = load_bundle(tmp_path / "b")
    api = FakeAPI(b)
    _run(api, b, tmp_path, skip_tracks=True)
    assert len(api.files) == 1
    (tmp_path / "ledger.json").unlink()
    r = _run(api, b, tmp_path, skip_tracks=True)
    assert len(api.files) == 1 and r.counts["attachments_existing"] == 1


def test_reactivation_failure_still_retires_those_reactivated(tmp_path):
    b = load_bundle(FIXTURE)
    first, second = sorted(b.member_uuids())[:2]
    api = FakeAPI(b, inactive={first, second})
    real = api.patch_subject
    calls = []

    def flaky(sid, payload):
        calls.append(payload)
        if payload == {"is_active": True} and len(calls) == 2:
            raise RuntimeError("503")
        real(sid, payload)

    api.patch_subject = flaky
    with pytest.raises(RuntimeError):
        _run(api, b, tmp_path)
    for m in (first, second):
        s = next(s for s in api.subjects if s["additional"]["smart_member_id"] == m)
        assert s["is_active"] is False
    assert ImportLedger(tmp_path / "ledger.json", "site|ca").reactivated() == []


def test_limit_moves_on_to_patrols_not_yet_imported(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path, limit=2, skip_tracks=True)
    _run(api, b, tmp_path, limit=2, skip_tracks=True)
    assert len(api.patrols) == 4


def test_attached_ids_are_dropped_once_events_are_done(tmp_path):
    import shutil

    shutil.copytree(FIXTURE, tmp_path / "b")
    b0 = load_bundle(tmp_path / "b")
    w = next(
        w
        for p in b0.patrols
        for leg in p["legs"]
        for w in leg["waypoints"]
        if w["attachments"]
    )
    path = tmp_path / "b" / w["attachments"][0]["path"]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"jpg")
    b = load_bundle(tmp_path / "b")
    _run(FakeAPI(b), b, tmp_path, skip_tracks=True)
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    assert all("attached" not in led.ids(p["uuid"]) for p in b.patrols)


def test_fresh_import_never_probes_events(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and not r.failed
    assert api.calls["create_event"] == 141 + 18
    assert api.calls["get_event"] == 0


def test_rerun_without_ledger_uses_the_patrol_event_list(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    created = api.calls["create_event"]
    (tmp_path / "ledger.json").unlink()
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and api.calls["create_event"] == created
    assert r.counts["events_existing"] == 141 + 18
    # the patrol GET carried the event ids; the event reads are the lazy file-list read in
    # _attach, one per waypoint with photos, and, with no ledger to say the reporters are
    # set, one per existing event to check them: all set, so nothing is patched
    assert api.calls["get_event"] == 1 + len(api.events)
    assert api.calls["patch_event"] == 0 and r.counts["events_reported_by_backfilled"] == 0


def _as_an_older_version_left_it(api, tmp_path):
    """A completed import whose events have no reported_by and whose ledger
    knows nothing of the reporters stage."""
    for e in api.events.values():
        e.pop("reported_by")
    led = json.loads((tmp_path / "ledger.json").read_text())
    for site in led.values():
        for rec in site["patrols"].values():
            rec["stages"] = [s for s in rec["stages"] if s != "reporters"]
    (tmp_path / "ledger.json").write_text(json.dumps(led))


def _stages(tmp_path):
    led = json.loads((tmp_path / "ledger.json").read_text())
    return [rec["stages"] for site in led.values() for rec in site["patrols"].values()]


def test_a_rerun_with_the_old_ledger_fills_reported_by_without_replaying_anything(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    n = len(api.events)
    assert all(e.get("reported_by") for e in api.events.values())   # every event names a subject
    _as_an_older_version_left_it(api, tmp_path)
    before, posts = Counter(api.calls), api.log.count("post_observations")
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0
    assert api.calls["patch_event"] == n and r.counts["events_reported_by_backfilled"] == n
    assert all(e["reported_by"]["content_type"] == "observations.subject" for e in api.events.values())
    # nothing else was written again: no event, patrol, track point or attachment
    for k in ("create_event", "create_events", "create_patrol"):
        assert api.calls[k] == before[k], k
    assert api.log.count("post_observations") == posts and len(api.files) == before["post_file"] + 0
    assert all("reporters" in st for st in _stages(tmp_path))
    # a third run has nothing to do and reads no event for it
    reads = api.calls["get_event"]
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and api.calls["patch_event"] == n and api.calls["get_event"] == reads


def test_a_rerun_with_an_old_ledger_gives_the_legs_their_locations_once(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    r = _run(api, b, tmp_path)
    located = [
        s for p in api.patrols.values() for s in p["patrol_segments"] if s.get("start_location")
    ]
    assert located and r.counts["legs_located"] == len(located)
    assert r.counts["legs_located_backfilled"] == 0 and not api.patches
    assert all("locations" in st for st in _stages(tmp_path))
    # as a version before leg locations left it: no locations stage in the ledger
    led = json.loads((tmp_path / "ledger.json").read_text())
    for site in led.values():
        for rec in site["patrols"].values():
            rec["stages"] = [s for s in rec["stages"] if s != "locations"]
    (tmp_path / "ledger.json").write_text(json.dumps(led))
    before, posts = Counter(api.calls), api.log.count("post_observations")
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and r.counts["legs_located_backfilled"] == len(located)
    # one patch a patrol that has a located leg, of those legs' two points and nothing else
    sent = [s for p in api.patches for s in p["patrol_segments"]]
    assert all(set(p) == {"patrol_segments"} for p in api.patches)
    assert sorted(s["id"] for s in sent) == sorted(s["id"] for s in located)
    assert all(set(s) == {"id", "start_location", "end_location"} for s in sent)
    for k in ("create_event", "create_events", "create_patrol", "patch_event"):
        assert api.calls[k] == before[k], k
    assert api.log.count("post_observations") == posts
    assert all("locations" in st for st in _stages(tmp_path))
    # a third run has nothing to do
    n = api.calls["patch_patrol"]
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and api.calls["patch_patrol"] == n
    assert r.counts["already_imported"] == len(b.patrols)


def test_a_fill_that_fails_part_way_finishes_on_the_next_run(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    n = len(api.events)
    _as_an_older_version_left_it(api, tmp_path)
    api.fail_patch_after = 1   # the first patch lands, the second raises
    r = _run(api, b, tmp_path)
    assert r.exit_code != 0 and api.calls["patch_event"] == 1
    assert not all("reporters" in st for st in _stages(tmp_path))
    # the count is what the site confirms: the one patch that landed, not the ones planned
    assert r.counts["events_reported_by_backfilled"] == 1 and r.counts["events_reported_by"] == 1
    api.fail_patch_after = None
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and api.calls["patch_event"] == n   # the one already set is not patched again
    assert all(e.get("reported_by") for e in api.events.values()) and all("reporters" in st for st in _stages(tmp_path))
    # the retry counts the one already set (read) with the ones it patched: every event on the site
    assert r.counts["events_reported_by_backfilled"] == n - 1 and r.counts["events_reported_by"] == n


def test_a_rejected_patch_in_duplicate_recovery_counts_no_reporter(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    victim = next(iter(api.patrols))
    orphans = [e for e in api.events.values() if any(s["id"] in e.get("patrol_segments", []) for s in api.patrols[victim]["patrol_segments"])]
    for e in orphans:
        e.pop("reported_by")
    del api.patrols[victim]
    (tmp_path / "ledger.json").unlink()
    api.fail_patch_after = 0   # every patch raises
    r = _run(api, b, tmp_path)
    assert len(r.failed) == 1 and r.counts["events_reported_by_backfilled"] == 0   # the recreated patrol fails on the patch
    # the recovered orphans have no reporter and are not counted as reported; the other patrols' events are
    assert r.counts["events_reported_by"] == len(api.events) - len(orphans)


def test_orphaned_events_after_a_deleted_patrol_are_recovered(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    created = api.calls["create_event"]
    # an admin deletes one patrol in ER; its events stay, with their ids, and (written by an
    # older version) without a reporter
    victim = next(iter(api.patrols))
    orphans = [e for e in api.events.values() if any(s["id"] in e.get("patrol_segments", []) for s in api.patrols[victim]["patrol_segments"])]
    for e in orphans:
        e.pop("reported_by")
    del api.patrols[victim]
    (tmp_path / "ledger.json").unlink()
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and not r.failed
    assert len(api.patrols) == 5 and api.calls["create_event"] == created
    # the duplicate-id 500 was turned into a probe, once per orphaned event
    assert api.calls["get_event"] > 0
    # the orphans were recovered as existing, not re-created, and given their reporter on that visit
    assert r.counts["events_existing"] > 0
    assert all(api.events[e["id"]].get("reported_by") for e in orphans) and orphans
    assert r.counts["events_reported_by_backfilled"] == len(orphans)


def _all_event_ids(b, uuids=None):
    from er_smart_sync.patrol_ids import er_id

    ns = namespace(ENDPOINT, b.ca_uuid)
    return [
        er_id(ns, "event", o["uuid"])
        for p in b.patrols
        if uuids is None or p["uuid"] in uuids
        for leg in p["legs"]
        for w in leg["waypoints"]
        for g in w["observation_groups"]
        for o in g["observations"]
    ]


def test_events_are_created_in_batches_not_one_by_one(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and api.calls["create_event"] == 141 + 18
    # 5 patrols; each patrol's parents (if any) and children go in a few lists
    assert 1 <= api.calls["create_events"] <= 15
    assert api.calls["get_event"] == 0
    # every child still points at a parent that exists
    for e in api.events.values():
        if e.get("collection"):
            assert e["collection"]["id"] in api.events


def test_a_rejected_batch_falls_back_to_single_posts(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    api.reject_event = next(iter(_all_event_ids(b)))  # one invalid observation
    orig = api.create_event

    def single(e):
        if e["id"] == api.reject_event:
            raise ERClientException("x\n\t 400 from ER. Message: invalid")
        return orig(e)

    api.create_event = single
    r = _run(api, b, tmp_path)
    # the patrol with the bad observation fails; every other event of every
    # other patrol is on the site; nothing is duplicated
    assert len(r.failed) == 1
    assert len(r.imported) == 4
    assert set(_all_event_ids(b, set(r.imported))) <= set(api.events)
    assert len(api.events) == api.calls["create_event"]
    # the bulk path was tried, then the failing patrol's other events landed
    assert api.calls["create_events"] > 0
    (bad_uuid,) = r.failed
    expected = set(_all_event_ids(b, {bad_uuid})) - {api.reject_event}
    assert expected and expected <= set(api.events)
    assert api.reject_event not in api.events
    assert "rejected" in r.failed[bad_uuid]


def _assert_ledger_consistent(led, api, b):
    from er_smart_sync.import_ledger import STAGES
    from er_smart_sync.patrol_ids import er_id

    ns = namespace(ENDPOINT, b.ca_uuid)
    for uuid, rec in led._site["patrols"].items():
        stages = rec["stages"]
        assert stages == list(STAGES[: len(stages)])
        if "patrol" in stages:
            assert er_id(ns, "patrol", uuid) in api.patrols
        if "events" in stages:
            assert set(_all_event_ids(b, {uuid})) <= set(api.events)


class SharedSite:
    """Several FakeAPI views over one set of dicts, as N workers would see
    one EarthRanger site."""

    def __init__(self, b, **kw):
        self.base = FakeAPI(b, **kw)

    def __call__(self):
        api = FakeAPI(self.base.b)
        for name in (
            "subjects",
            "patrols",
            "events",
            "sources",
            "observations",
            "files",
            "calls",
            "patches",
            "patches_subjects",
        ):
            setattr(api, name, getattr(self.base, name))
        api.collection, api.event_types = self.base.collection, self.base.event_types
        api.fail_patrol = self.base.fail_patrol
        for name in ("create_source", "create_event", "create_events"):
            if name in self.base.__dict__:  # a test monkeypatched the base instance
                setattr(api, name, self.base.__dict__[name])
        return api


def _run_workers(site, b, tmp_path, workers, **kw):
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    api = site()
    report = run_preflight(api, b, checks=[check_event_types])
    return run_import(
        api,
        b,
        endpoint=ENDPOINT,
        ledger=led,
        opts=ImportOptions(timezone="Africa/Libreville", workers=workers, **kw),
        ns=namespace(ENDPOINT, b.ca_uuid),
        importer_version="t",
        report=report,
        api_factory=site,
    )


def test_workers_import_everything_once(tmp_path):
    b = load_bundle(FIXTURE)
    site = SharedSite(b)
    r = _run_workers(site, b, tmp_path, workers=4)
    assert r.exit_code == 0 and len(r.imported) == 5 and not r.failed
    assert len(site.base.patrols) == 5
    assert len(site.base.events) == 141 + 18
    r2 = _run_workers(site, b, tmp_path, workers=4)
    assert r2.counts["already_imported"] == 5


def test_a_worker_without_a_client_fails_one_patrol_not_the_run(tmp_path):
    b = load_bundle(FIXTURE)
    site = SharedSite(b)
    calls = {"n": 0}

    def flaky():  # call 1 builds the main-thread API, call 2 is the first worker
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("token endpoint answered 503")
        return site()

    r = _run_workers(flaky, b, tmp_path, workers=4)
    assert len(r.failed) == 1 and len(r.imported) == 4
    assert "RuntimeError" in next(iter(r.failed.values()))
    r2 = _run_workers(site, b, tmp_path, workers=4)
    assert r2.exit_code == 0 and not r2.failed and len(site.base.patrols) == 5


def test_workers_share_one_source_per_leader(tmp_path):
    b = load_bundle(FIXTURE)
    site = SharedSite(b)
    real = site.base.create_source

    def once(p):  # das: a second create for the same manufacturer id fails
        if p["manufacturer_id"] in site.base.sources:
            raise ERClientException("x\n\t 400 from ER. Message: exists")
        return real(p)

    site.base.create_source = once
    r = _run_workers(site, b, tmp_path, workers=4)
    assert not r.failed
    tracked = {t["leg_uuid"] for t in b.tracks}
    leaders = {
        next(m["employee_uuid"] for m in leg["members"] if m["leader"])
        for p in b.patrols
        for leg in p["legs"]
        if leg["uuid"] in tracked
    }
    assert len(site.base.sources) == len(leaders)


def test_workers_still_retire_reactivated_members_on_failure(tmp_path):
    b = load_bundle(FIXTURE)
    retired = sorted(b.member_uuids())[:2]
    site = SharedSite(b, inactive=retired)
    site.base.fail_patrol = b.patrols[2]["id"]
    r = _run_workers(site, b, tmp_path, workers=3)
    assert len(r.failed) == 1
    for s in site.base.subjects:
        if s["additional"]["smart_member_id"] in retired:
            assert s["is_active"] is False
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    _assert_ledger_consistent(led, site.base, b)
    (bad_uuid,) = r.failed
    assert not {"events", "tracks"} & led.stages(bad_uuid)


def test_interrupt_propagates_and_still_retires(tmp_path):
    b = load_bundle(FIXTURE)
    retired = sorted(b.member_uuids())[:2]
    site = SharedSite(b, inactive=retired)
    victim = b.patrols[1]["id"]

    def factory():
        api = site()
        real = api.create_patrol

        def create_patrol(p):
            if p["title"] == victim:
                raise KeyboardInterrupt
            return real(p)

        api.create_patrol = create_patrol
        return api

    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    api = site()
    report = run_preflight(api, b, checks=[check_event_types])
    with pytest.raises(KeyboardInterrupt):
        run_import(
            api,
            b,
            endpoint=ENDPOINT,
            ledger=led,
            opts=ImportOptions(timezone="Africa/Libreville", workers=3),
            ns=namespace(ENDPOINT, b.ca_uuid),
            importer_version="t",
            report=report,
            api_factory=factory,
        )
    # members were reactivated before the interrupt, and retired after it
    reactivated = {
        sid
        for sid, payload in site.base.patches_subjects
        if payload == {"is_active": True}
    }
    retired_ids = {
        s["id"]
        for s in site.base.subjects
        if s["additional"]["smart_member_id"] in retired
    }
    assert reactivated == retired_ids
    for s in site.base.subjects:
        if s["additional"]["smart_member_id"] in retired:
            assert s["is_active"] is False
    _assert_ledger_consistent(
        ImportLedger(tmp_path / "ledger.json", "site|ca"), site.base, b
    )


def test_get_or_create_source_recovers_from_a_lost_create_race():
    import threading

    from er_smart_sync.patrol_import import _get_or_create_source

    class Racy:
        def __init__(self, reads):
            self.reads = list(reads)

        def get_source(self, mid):
            return self.reads.pop(0)

        def create_source(self, p):
            raise ERClientException("x\n\t 400 from ER. Message: exists")

    cache: dict = {}
    api = Racy([None, {"id": "src-1"}])
    got = _get_or_create_source(api, "smart:m", "m", cache, threading.Lock())
    assert got == "src-1" and cache == {"smart:m": "src-1"}
    with pytest.raises(ERClientException):
        _get_or_create_source(Racy([None, None]), "smart:n", "n", {}, threading.Lock())


def test_progress_is_reported_per_phase(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    seen = []
    _run(api, b, tmp_path, progress=seen.append)
    assert [p["phase"] for p in seen] == ["events"] * 6 + ["tracks"] * 6
    assert seen[0]["done"] == 0 and seen[6]["done"] == 0
    assert seen[5]["done"] == seen[-1]["done"] == 5 and seen[-1]["total"] == 5
    assert set(seen[5]) == {
        "phase",
        "total",
        "done",
        "failed",
        "already_imported",
        "phase_skipped",
    }


def test_the_tracks_phase_reports_its_track_points(tmp_path):
    # track work goes by points, not patrols: a caller that estimates the time
    # left from patrols is far out when a few patrols hold most of the points
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    seen = []
    _run(api, b, tmp_path, progress=seen.append)
    tracks = [p for p in seen if p["phase"] == "tracks"]
    total = sum(b.tracks.points(p["uuid"]) for p in b.patrols)
    assert total > 0
    assert all(p["points_total"] == total for p in tracks)
    assert tracks[0]["points_done"] == 0 and tracks[-1]["points_done"] == total
    done = [p["points_done"] for p in tracks]
    assert done == sorted(done)


def test_track_points_leave_out_patrols_whose_tracks_are_done(tmp_path):
    # a continuation: the points of patrols the phase skips are not work to do
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    seen = []
    _run(api, b, tmp_path, progress=seen.append)
    tracks = [p for p in seen if p["phase"] == "tracks"]
    assert tracks and all(
        p["points_total"] == 0 and p["points_done"] == 0 for p in tracks
    )


def test_a_phase_reports_the_patrols_it_skipped_from_the_ledger(tmp_path):
    # a continuation stopped in the events phase: those patrols are not fully
    # done, but the events phase skips them in seconds; the page must not
    # count them as work done at the phase's rate
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path, skip_tracks=True)
    seen = []
    _run(api, b, tmp_path, progress=seen.append)
    events = [p for p in seen if p["phase"] == "events"]
    tracks = [p for p in seen if p["phase"] == "tracks"]
    assert events[-1]["phase_skipped"] == 5 and events[-1]["already_imported"] == 0
    assert tracks[-1]["phase_skipped"] == 0


def test_tracks_start_after_every_patrols_events(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    last_events = max(i for i, c in enumerate(api.log) if c == "create_events")
    assert last_events < api.log.index("post_observations")


def test_a_patrol_whose_events_fail_still_gets_its_tracks(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    tracked = {t["patrol_uuid"] for t in b.tracks}
    p = next(
        p for p in b.patrols if p["uuid"] in tracked and _all_event_ids(b, {p["uuid"]})
    )
    api.reject_event = _all_event_ids(b, {p["uuid"]})[0]
    orig = api.create_event

    def single(e):
        if e["id"] == api.reject_event:
            raise ERClientException("x\n\t 400 from ER. Message: invalid")
        return orig(e)

    api.create_event = single
    r = _run(api, b, tmp_path)
    assert p["uuid"] in r.failed and p["uuid"] not in r.imported
    stages = ImportLedger(tmp_path / "ledger.json", "site|ca").stages(p["uuid"])
    assert "tracks" in stages and "events" not in stages
    assert len(r.imported) == 4


def test_a_patrol_not_created_closes_the_tracks_phase_as_failed(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    api.fail_patrol = "SMART_000003"
    seen = []
    r = _run(api, b, tmp_path, progress=seen.append)
    (reason,) = r.failed.values()
    assert "boom" in reason and "; " not in reason
    assert (
        seen[-1]["phase"] == "tracks"
        and seen[-1]["done"] == 5
        and seen[-1]["failed"] == 1
    )


def test_a_stop_in_the_events_phase_skips_the_tracks_phase(tmp_path):
    import threading

    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    stop = threading.Event()
    r = _run(
        api, b, tmp_path, progress=lambda p: p["done"] >= 2 and stop.set(), stop=stop
    )
    assert r.stopped_early and "post_observations" not in api.log


def test_a_rerun_with_events_done_goes_straight_to_tracks(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path, skip_tracks=True)
    api.log.clear()
    api.calls.clear()
    r = _run(api, b, tmp_path)
    assert "create_events" not in api.log and "post_observations" in api.log
    assert len(r.imported) == 5 and r.counts["already_imported"] == 0


def test_a_set_stop_event_starts_no_more_patrols(tmp_path):
    import threading

    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    stop = threading.Event()
    r = _run(
        api, b, tmp_path, progress=lambda p: p["done"] >= 1 and stop.set(), stop=stop
    )
    assert r.stopped_early is True
    assert (
        len(r.imported) + len(r.failed) == 0
    )  # the one patrol started has its events, not yet its tracks


def test_a_rejected_event_is_not_counted_as_reported(tmp_path):
    """Every event in the fixture gets a reporter (its leg has a leader), so the
    count is every planned event but the one das rejected singly as well."""
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    api.reject_event = next(iter(_all_event_ids(b)))
    orig = api.create_event

    def single(e):
        if e["id"] == api.reject_event:
            raise ERClientException("x\n\t 400 from ER. Message: invalid")
        return orig(e)

    api.create_event = single
    r = _run(api, b, tmp_path)
    assert api.reject_event not in api.events
    # 141 observation events and 18 collection parents are planned, each with a reporter; one was rejected
    assert r.counts["events_reported_by"] == 141 + 18 - 1
    assert r.counts["events_reported_by"] == r.counts["events_created"] + r.counts["events_existing"]


def test_a_reporters_only_run_counts_what_it_filled_as_reported(tmp_path):
    b = load_bundle(FIXTURE)
    api = FakeAPI(b)
    _run(api, b, tmp_path)
    n = len(api.events)
    _as_an_older_version_left_it(api, tmp_path)
    r = _run(api, b, tmp_path)
    assert r.counts["events_reported_by_backfilled"] == n and r.counts["events_reported_by"] == n


# ---- bundle version 2: tracks are read for the patrol being imported
def _state(site):
    dump = lambda x: json.dumps(x, sort_keys=True, default=str)  # noqa: E731
    base = site.base
    return (
        sorted(dump(p) for p in base.patrols.values()),
        sorted(dump(e) for e in base.events.values()),
        sorted(dump(o) for o in base.observations),
        sorted(base.sources),
    )


@pytest.mark.parametrize("workers", [1, 4])
def test_a_v2_bundle_imports_the_same_as_v1(tmp_path, workers):
    from .bundle_v2 import to_v2

    v1, v2 = load_bundle(FIXTURE), load_bundle(to_v2(FIXTURE, tmp_path / "v2"))
    old, new = SharedSite(v1), SharedSite(v2)
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    r1 = _run_workers(old, v1, tmp_path / "a", workers=workers)
    r2 = _run_workers(new, v2, tmp_path / "b", workers=workers)
    assert r2.exit_code == 0 and not r2.failed and len(r2.imported) == 5
    assert r2.counts == r1.counts and r2.counts["track_points"] > 0
    assert _state(new) == _state(old) and len(new.base.observations) > 0


def test_a_bad_track_line_fails_that_patrol_and_no_other(tmp_path):
    from .bundle_v2 import to_v2

    d = to_v2(FIXTURE, tmp_path / "v2")
    index = json.loads((d / "tracks.index.json").read_text())["patrols"]
    bad = min(index, key=lambda u: index[u]["offset"])
    raw = bytearray((d / "tracks.jsonl").read_bytes())
    raw[index[bad]["offset"]] = ord("[")
    (d / "tracks.jsonl").write_bytes(bytes(raw))
    b = load_bundle(d)
    r = _run(FakeAPI(b), b, tmp_path)
    assert list(r.failed) == [bad] and "BundleError" in r.failed[bad] and bad in r.failed[bad]
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    for p in b.patrols:
        if p["uuid"] != bad:
            assert {"patrol", "events", "tracks"} <= led.stages(p["uuid"])
    assert not led.stages(bad)


def test_importing_does_not_hold_the_other_patrols_tracks(tmp_path):
    import tracemalloc

    from .bundle_v2 import to_v2
    from .test_bundle import pad

    def peak(d, work):
        work.mkdir()
        tracemalloc.start()
        b = load_bundle(d)
        r = _run(FakeAPI(b), b, work)
        _, p = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert r.exit_code == 0 and len(r.imported) == 5
        return p

    d = to_v2(FIXTURE, tmp_path / "v2")
    small = peak(d, tmp_path / "w1")
    size = pad(d, 32)
    big = peak(d, tmp_path / "w2")
    assert big - small < 12 * 1048576, f"{(big - small) / 1048576:.1f} MiB more for a {size / 1048576:.0f} MiB tracks.jsonl"


# ── POLYGON attributes ────────────────────────────────────────────


def _polygon_bundle(tmp_path, hkey):
    """The fixture, the first observation of `hkey` given a polygon."""
    import shutil

    shutil.copytree(FIXTURE, tmp_path / "b")
    f = tmp_path / "b" / "patrols.json"
    doc = json.loads(f.read_text())
    square = [[11.0, -0.2], [11.001, -0.2], [11.001, -0.199], [11.0, -0.199], [11.0, -0.2]]
    first = next(
        o
        for p in doc["patrols"]
        for leg in p["legs"]
        for w in leg["waypoints"]
        for g in w["observation_groups"]
        for o in g["observations"]
        if o.get("category_hkey") == hkey
    )
    first["attributes"].append(
        {
            "key": "boundary",
            "type": "POLYGON",
            "value": {"type": "Polygon", "coordinates": [square]},
            "area": 12.5,
        }
    )
    f.write_text(json.dumps(doc))
    return load_bundle(tmp_path / "b"), first["uuid"], square


def _types(b, polygon_hkey=None):
    return [
        {
            "value": f"smart-ca-import_{h.strip('.').replace('.', '_')}",
            "is_active": True,
            "category": "c",
            "geometry_type": "Polygon" if h == polygon_hkey else "Point",
        }
        for h in b.observed_category_hkeys()
    ]


def test_events_of_a_polygon_event_type_are_written_with_a_geometry(tmp_path):
    hkey = sorted(load_bundle(FIXTURE).observed_category_hkeys())[0]
    b, obs_uuid, square = _polygon_bundle(tmp_path, hkey)
    value = f"smart-ca-import_{hkey.strip('.').replace('.', '_')}"
    api = FakeAPI(b, event_types=_types(b, polygon_hkey=hkey))
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and not r.failed
    of_type = [e for e in api.events.values() if e["event_type"] == value]
    others = [e for e in api.events.values() if e["event_type"] != value]
    assert of_type and all("location" not in e for e in of_type)
    assert all("geometry" not in e for e in others)
    real = [e for e in of_type if not e["event_details"]["smart_"]["synthetic_geometry"]]
    (ev,) = [e for e in real if "geometry" in e]
    assert ev["event_details"]["smart_"]["observation_uuid"] == obs_uuid
    assert ev["geometry"]["geometry"]["coordinates"] == [square]
    assert ev["geometry"]["properties"] == {"smart_synthetic": False, "smart_area": 12.5}
    drawn = [e for e in of_type if e["event_details"]["smart_"]["synthetic_geometry"]]
    assert len(drawn) == len(of_type) - 1
    assert all(e["geometry"]["properties"] == {"smart_synthetic": True} for e in drawn)
    assert r.counts["events_polygon"] == 1
    assert r.counts["events_polygon_synthetic"] == len(drawn)
    assert "events_polygon_left_out" not in r.counts


def test_a_polygon_for_a_point_event_type_is_counted_as_left_out(tmp_path):
    hkey = sorted(load_bundle(FIXTURE).observed_category_hkeys())[0]
    b, _obs, _square = _polygon_bundle(tmp_path, hkey)
    api = FakeAPI(b, event_types=_types(b))
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and not r.failed
    assert all("geometry" not in e for e in api.events.values())
    assert r.counts["events_polygon_left_out"] == 1
    assert "events_polygon" not in r.counts


def test_a_smart_shape_that_is_not_a_polygon_is_counted_with_the_triangles(tmp_path):
    hkey = sorted(load_bundle(FIXTURE).observed_category_hkeys())[0]
    b, obs_uuid, square = _polygon_bundle(tmp_path, hkey)
    f = tmp_path / "b" / "patrols.json"
    doc = json.loads(f.read_text())
    for p in doc["patrols"]:
        for leg in p["legs"]:
            for w in leg["waypoints"]:
                for g in w["observation_groups"]:
                    for o in g["observations"]:
                        if o["uuid"] == obs_uuid:
                            o["attributes"][-1]["value"] = {
                                "type": "MultiPolygon",
                                "coordinates": [[[square[0], square[1], square[0]]]],
                            }
    f.write_text(json.dumps(doc))
    b = load_bundle(tmp_path / "b")
    value = f"smart-ca-import_{hkey.strip('.').replace('.', '_')}"
    api = FakeAPI(b, event_types=_types(b, polygon_hkey=hkey))
    r = _run(api, b, tmp_path)
    assert r.exit_code == 0 and not r.failed
    of_type = [e for e in api.events.values() if e["event_type"] == value]
    assert all(e["geometry"]["properties"] == {"smart_synthetic": True} for e in of_type)
    assert r.counts["events_polygon_synthetic"] == len(of_type)
    assert r.counts["events_polygon_synthetic_not_a_polygon"] == 1
    assert "events_polygon" not in r.counts
    (ev,) = [
        e
        for e in of_type
        if e["event_details"]["smart_"]["synthetic_geometry_reason"] == "not_a_polygon"
    ]
    assert ev["event_details"]["smart_"]["observation_uuid"] == obs_uuid


# ── several event type sets ──────────────────────────────────────────────


def test_the_import_counts_events_by_route(tmp_path):
    """Two sets: the base data model's has every category, a configurable
    model's has one. Waypoints marked with the model send that category to
    its set; the same category on an unmarked waypoint is the model's alone,
    so it goes there too; everything else goes to the base set."""
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import category_path

    b = load_bundle(FIXTURE)
    cats = sorted(b.observed_category_hkeys())
    own = cats[0]
    marked = 0
    for i, w in enumerate(b.waypoints()):
        if i % 2 == 0:
            w["configurable_model_uuid"] = "AA-11"
    expect = Counter()
    for w in b.waypoints():
        for g in w["observation_groups"]:
            for o in g["observations"]:
                if o["category_hkey"] != own:
                    expect["base"] += 1
                elif w.get("configurable_model_uuid"):
                    expect["waypoint_model"] += 1
                else:
                    expect["category"] += 1
    assert expect["waypoint_model"] and expect["category"] and expect["base"]
    types = [{"value": f"base_{category_path(h)}", "is_active": True} for h in cats]
    types.append({"value": f"herders_{category_path(own)}", "is_active": True})
    api = FakeAPI(b, event_types=types)
    sets = (EventTypeSet(None, "base"), EventTypeSet("aa11", "herders"))
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    r = run_import(
        api,
        b,
        endpoint=ENDPOINT,
        ledger=led,
        opts=ImportOptions(timezone="Africa/Libreville", event_type_sets=sets),
        ns=namespace(ENDPOINT, b.ca_uuid),
        importer_version="t",
        report=run_preflight(api, b, checks=[check_event_types], event_type_sets=sets),
    )
    assert r.exit_code == 0 and not r.failed
    assert r.report.routing["sets"][1]["waypoint_model"] == expect["waypoint_model"]
    for rule in ("waypoint_model", "category", "base"):
        assert r.counts[f"events_route_{rule}"] == expect[rule], rule
    assert r.counts["observations_unmapped"] == 0
    by_type = Counter(
        e["event_type"].split("_")[0]
        for e in api.events.values()
        if e["event_type"] != "incident_collection"
    )
    assert by_type == {
        "herders": expect["waypoint_model"] + expect["category"],
        "base": expect["base"],
    }


def _two_sets(b):
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import category_path

    cats = sorted(b.observed_category_hkeys())
    types = [
        {"value": f"{p}_{category_path(h)}", "is_active": True}
        for h in cats
        for p in ("base", "herders")
    ]
    return FakeAPI(b, event_types=types), EventTypeSet


def _run_sets(api, b, tmp_path, sets, **kw):
    skip = kw.get("skip_models", ())
    return run_import(
        api,
        b,
        endpoint=ENDPOINT,
        ledger=ImportLedger(tmp_path / "ledger.json", "site|ca"),
        opts=ImportOptions(timezone="Africa/Libreville", event_type_sets=sets, **kw),
        ns=namespace(ENDPOINT, b.ca_uuid),
        importer_version="t",
        report=run_preflight(
            api, b, checks=[check_event_types], event_type_sets=sets, skip_models=skip
        ),
    )


M1, M2 = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa", "cccccccc-3333-4333-8333-cccccccccccc"


def test_a_patrol_of_a_skipped_model_is_not_loaded_nor_its_track(tmp_path):
    b = load_bundle(FIXTURE)
    gone, kept = b.patrols[0], b.patrols[1:]
    for p in b.patrols:
        for leg in p["legs"]:
            for w in leg["waypoints"]:
                w["configurable_model_uuid"] = M2 if p is gone else M1
    n_gone = sum(
        len(g["observations"])
        for leg in gone["legs"]
        for w in leg["waypoints"]
        for g in w["observation_groups"]
    )
    assert n_gone
    api, EventTypeSet = _two_sets(b)
    sets = (EventTypeSet(None, "base"), EventTypeSet(M1, "herders"))
    r = _run_sets(api, b, tmp_path, sets, skip_models=(M2,))
    assert r.exit_code == 0 and sorted(r.imported) == sorted(p["uuid"] for p in kept)
    assert (
        r.counts["patrols_left_out"] == 1
        and r.counts["observations_left_out"] == n_gone
    )
    assert len(api.patrols) == len(kept)
    gone_legs = {leg["uuid"] for leg in gone["legs"]}
    writes = sum(api.calls.values())
    assert all(
        e["event_type"].startswith("herders_")
        for e in api.events.values()
        if e["event_type"] != "incident_collection"
    )
    r2 = _run_sets(api, b, tmp_path, sets, skip_models=(M2,))
    assert r2.exit_code == 0 and sum(api.calls.values()) == writes
    assert r2.counts["patrols_left_out"] == 1
    assert (
        gone_legs
    )  # the fake keeps no per-leg record of tracks; the patrol count is the check


def test_a_skipped_category_leaves_its_events_out_of_a_patrol_that_is_loaded(tmp_path):
    b = load_bundle(FIXTURE)
    cats = Counter(
        o["category_hkey"]
        for w in b.waypoints()
        for g in w["observation_groups"]
        for o in g["observations"]
    )
    skip, n = cats.most_common(1)[0]
    api, EventTypeSet = _two_sets(b)
    sets = (EventTypeSet(None, "base", frozenset({skip})),)
    r = _run_sets(api, b, tmp_path, sets)
    assert r.exit_code == 0 and r.counts["observations_left_out"] == n
    assert r.counts["observations_unmapped"] == 0
    from er_smart_sync.preflight import category_path

    types = {e["event_type"] for e in api.events.values()}
    assert f"base_{category_path(skip)}" not in types and len(types) > 1


def test_patrols_with_no_observations_follow_their_own_choice(tmp_path):
    b = load_bundle(FIXTURE)
    empty = b.patrols[0]
    for leg in empty["legs"]:
        leg["waypoints"] = []
    api, EventTypeSet = _two_sets(b)
    sets = (EventTypeSet(None, "base"),)
    bare = {
        p["uuid"]
        for p in b.patrols
        if not any(
            g["observations"]
            for leg in p["legs"]
            for w in leg["waypoints"]
            for g in w["observation_groups"]
        )
    }
    assert empty["uuid"] in bare
    r = _run_sets(api, b, tmp_path, sets, skip_patrols_without_observations=True)
    assert not bare & set(r.imported) and len(r.imported) == len(b.patrols) - len(bare)
    assert r.counts["patrols_left_out"] == len(bare)
    assert r.counts["observations_left_out"] == 0
    api2, _ = _two_sets(b)
    r = _run_sets(api2, b, tmp_path / "x", sets)
    assert empty["uuid"] in r.imported and r.counts["patrols_left_out"] == 0


def test_history_left_out_by_one_run_is_loaded_by_a_later_run_that_chooses_it(tmp_path):
    from er_smart_sync.preflight import category_path

    b = load_bundle(FIXTURE)
    cats = Counter(
        o["category_hkey"]
        for w in b.waypoints()
        for g in w["observation_groups"]
        for o in g["observations"]
    )
    skip, n = cats.most_common(1)[0]
    of_skip = lambda api: sum(  # noqa: E731
        1 for e in api.events.values() if e["event_type"] == f"base_{category_path(skip)}"
    )
    api, EventTypeSet = _two_sets(b)
    without = (EventTypeSet(None, "base", frozenset({skip})),)
    r1 = _run_sets(api, b, tmp_path, without)
    assert r1.exit_code == 0 and r1.counts["observations_left_out"] == n
    assert of_skip(api) == 0
    # the same choice again: nothing is opened again
    again = _run_sets(api, b, tmp_path, without)
    assert again.counts["events_created"] == 0 and "patrols_reopened" not in again.counts
    # the category is now chosen: the patrols that held it back are written again
    r2 = _run_sets(api, b, tmp_path, (EventTypeSet(None, "base"),))
    assert r2.exit_code == 0 and not r2.failed and not r2.incidents_failed
    assert r2.counts["observations_left_out"] == 0
    assert of_skip(api) == n
    assert r2.counts["patrols_reopened"] + r2.counts["incidents_reopened"] > 0
    r3 = _run_sets(api, b, tmp_path, (EventTypeSet(None, "base"),))
    assert r3.counts["events_created"] == 0 and "patrols_reopened" not in r3.counts


def _obs_by_patrol(b):
    """{patrol uuid: the category of each of its observations}."""
    return {
        p["uuid"]: [
            o["category_hkey"]
            for leg in p["legs"]
            for w in leg["waypoints"]
            for g in w["observation_groups"]
            for o in g["observations"]
        ]
        for p in b.patrols
    }


def _types_of(api, prefix):
    return Counter(
        e["event_type"] for e in api.events.values() if e["event_type"].startswith(prefix)
    )


def test_observations_without_a_route_are_held_back_and_loaded_once_they_have_one(
    tmp_path,
):
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import category_path

    b = load_bundle(FIXTURE)
    by_patrol = _obs_by_patrol(b)
    cats = Counter(h for hs in by_patrol.values() for h in hs)
    own = cats.most_common()[-1][0]  # the one category the model's set has
    types = [{"value": f"base_{category_path(h)}", "is_active": True} for h in cats]
    types.append({"value": f"herders_{category_path(own)}", "is_active": True})
    api = FakeAPI(b, event_types=types)
    model = (EventTypeSet("aa11", "herders"),)
    r1 = _run_sets(api, b, tmp_path, model)
    assert r1.exit_code == 0 and not r1.failed
    # a patrol none of whose observations has an event type is not created
    none = {u for u, hs in by_patrol.items() if hs and own not in hs}
    assert none and r1.counts["patrols_left_out"] == len(none)
    assert not none & set(r1.imported)
    assert not _types_of(api, "base_")
    assert r1.counts["observations_unmapped"] == sum(
        n for h, n in cats.items() if h != own
    )
    # the base data model joins: what had no route is written, each once
    both = (EventTypeSet(None, "base"), *model)
    r2 = _run_sets(api, b, tmp_path, both)
    assert r2.exit_code == 0 and not r2.failed
    assert sum(_types_of(api, "base_").values()) == sum(
        n for h, n in cats.items() if h != own
    )
    assert none <= set(r2.imported)
    r3 = _run_sets(api, b, tmp_path, both)
    assert r3.counts["events_created"] == 0 and "patrols_reopened" not in r3.counts


def test_choosing_what_was_held_back_loads_it_even_when_as_much_is_now_left_out(
    tmp_path,
):
    from er_smart_sync.preflight import category_path

    b = load_bundle(FIXTURE)
    by_patrol = _obs_by_patrol(b)
    # a patrol with two categories, as many observations of the one as the other
    a, other = next(
        (x, y)
        for hs in by_patrol.values()
        for x in sorted(set(hs))
        for y in sorted(set(hs))
        if x != y and hs.count(x) == hs.count(y)
    )
    api, EventTypeSet = _two_sets(b)
    _run_sets(api, b, tmp_path, (EventTypeSet(None, "base", frozenset({a})),))
    assert _types_of(api, "base_")[f"base_{category_path(a)}"] == 0
    r = _run_sets(api, b, tmp_path, (EventTypeSet(None, "base", frozenset({other})),))
    assert r.exit_code == 0 and not r.failed
    total = sum(hs.count(a) for hs in by_patrol.values())
    assert _types_of(api, "base_")[f"base_{category_path(a)}"] == total


def test_what_a_routed_run_held_back_is_loaded_by_a_later_run_with_one_prefix(tmp_path):
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import category_path

    b = load_bundle(FIXTURE)
    cats = Counter(h for hs in _obs_by_patrol(b).values() for h in hs)
    a, n = cats.most_common(1)[0]
    api = FakeAPI(b, event_types=_types(b))
    held = (EventTypeSet(None, "smart-ca-import", frozenset({a})),)
    r1 = _run_sets(api, b, tmp_path, held)
    assert r1.exit_code == 0 and r1.counts["observations_left_out"] >= n
    of_a = f"smart-ca-import_{category_path(a)}"
    assert _types_of(api, "smart-ca-import_")[of_a] == 0
    # the same site and ledger, now with the one prefix and nothing left out
    r2 = _run(api, b, tmp_path, event_type_prefix="smart-ca-import")
    assert r2.exit_code == 0 and not r2.failed
    assert _types_of(api, "smart-ca-import_")[of_a] == n and r2.counts["patrols_reopened"]
    r3 = _run(api, b, tmp_path, event_type_prefix="smart-ca-import")
    assert r3.counts["events_created"] == 0 and "patrols_reopened" not in r3.counts
