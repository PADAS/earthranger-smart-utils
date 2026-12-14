"""Independent incidents: SMART waypoints recorded outside any patrol, written
as the events a patrol's waypoint becomes, on no patrol."""

import copy
import json
import uuid
from pathlib import Path

import pytest

from er_smart_sync.bundle import BundleError, load_bundle
from er_smart_sync.import_ledger import ImportLedger
from er_smart_sync.patrol_ids import er_id, namespace
from er_smart_sync.patrol_import import ImportOptions, run_import, select_incidents
from er_smart_sync.preflight import check_event_types, check_observers, run_preflight
from er_smart_sync.smart_to_er_patrol_schema import build_subjects
from er_smart_sync.smart_to_er_patrols import Resolver, build_waypoint
from tests.bundle_v2 import to_v2
from tests.test_patrol_import import ENDPOINT, FIXTURE, FakeAPI

OBSERVER = "0b5e7e00-0000-4000-8000-000000000001"
# the one patrol attachment the demo bundle lists, and never held
OTHER = "attachments/5d246feb-7793-40f8-8b48-62ca83db67b2/carcass.jpg"  # recorded incidents, never patrolled


def _u(n: int) -> str:
    return str(uuid.UUID(int=0x1C1DE47 << 64 | n))


def with_incidents(tmp_path: Path, n: int = 3, patrols: bool = True) -> Path:
    """The demo bundle as version 3: `n` incidents made from its own waypoints
    that have observations. The first has two observations, a file of its own
    and a file on its second observation; the last has no observer."""
    dst = to_v2(FIXTURE, tmp_path / "bundle")
    doc = json.loads((dst / "patrols.json").read_text())
    wps = [
        w
        for p in doc["patrols"]
        for leg in p["legs"]
        for w in leg["waypoints"]
        if any(g["observations"] for g in w["observation_groups"])
    ]
    out = []
    for i in range(n):
        w = copy.deepcopy(wps[i])
        del w["leg_day_uuid"]
        w.update(
            uuid=_u(i),
            id=f"INC-{i + 1}",
            source="INDINC",
            incident_type="incident",
            configurable_model_uuid=None,
            attachments=[],
            time=f"2021-06-0{i + 1}T09:00:00+01:00",
        )
        k = 0
        for g in w["observation_groups"]:
            g["uuid"] = _u(1000 + i * 10 + k)
            for o in g["observations"]:
                k += 1
                o.update(
                    uuid=_u(2000 + i * 10 + k), employee_uuid=OBSERVER, attachments=[]
                )
        out.append(w)
    first = out[0]
    second = copy.deepcopy(first["observation_groups"][0]["observations"][0])
    second["uuid"] = _u(2999)
    first["observation_groups"][0]["observations"].append(second)
    first["attachments"] = [
        {
            "uuid": _u(3000),
            "filename": "scene.jpg",
            "path": f"attachments/{first['uuid']}/scene.jpg",
        }
    ]
    second["attachments"] = [
        {
            "uuid": _u(3001),
            "filename": "ct_photo_0.png",
            "path": f"attachments/{first['uuid']}/ct_photo_0.png",
        }
    ]
    files = dst / "attachments" / first["uuid"]
    files.mkdir(parents=True)
    (files / "scene.jpg").write_bytes(b"scene")
    (files / "ct_photo_0.png").write_bytes(b"photo")
    for o in out[-1]["observation_groups"][0]["observations"]:
        o["employee_uuid"] = None
    (dst / "incidents.json").write_text(json.dumps({"incidents": out}))
    if not patrols:
        (dst / "patrols.json").write_text(json.dumps({"patrols": []}))
        (dst / "tracks.jsonl").write_bytes(b"")
        (dst / "tracks.index.json").write_text(json.dumps({"patrols": {}}))
    m = json.loads((dst / "manifest.json").read_text())
    m["bundle_schema_version"] = 3
    (dst / "manifest.json").write_text(json.dumps(m))
    return dst


def site(b):
    api = FakeAPI(b)
    api.subjects.append(
        {
            "id": "s-observer",
            "name": "observer",
            "is_active": True,
            "additional": {"smart_member_id": OBSERVER},
        }
    )
    return api


def run(api, b, tmp_path, **kw):
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    report = run_preflight(api, b, checks=[check_event_types])
    progress = kw.pop("progress", None)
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
    )


def test_a_version_3_bundle_carries_its_incidents(tmp_path):
    b = load_bundle(with_incidents(tmp_path))
    assert [w["id"] for w in b.incidents] == ["INC-1", "INC-2", "INC-3"] and len(
        b.patrols
    ) == 5
    assert b.incident_observer_uuids() == {OBSERVER}
    assert load_bundle(to_v2(FIXTURE, tmp_path / "v2")).incidents == []


def test_a_version_3_bundle_without_its_incidents_file_is_refused(tmp_path):
    d = with_incidents(tmp_path)
    (d / "incidents.json").unlink()
    with pytest.raises(BundleError, match="incidents.json"):
        load_bundle(d)


def test_an_incident_becomes_the_events_a_waypoint_does_on_no_patrol(tmp_path):
    b = load_bundle(with_incidents(tmp_path))
    ns = namespace(ENDPOINT, b.ca_uuid)
    w = b.incidents[1]
    o = w["observation_groups"][0]["observations"][0]
    r = Resolver(
        subjects={OBSERVER: "s-observer"},
        teams={},
        patrol_types={},
        event_types={o["category_hkey"]: "t1"},
        collection_type="incident_collection",
    )
    as_incident = build_waypoint(b, w, None, ns, r, None)
    as_waypoint = build_waypoint(b, {**w, "leg_day_uuid": "x"}, "seg-1", ns, r, None)
    (ev,) = as_incident.events
    assert "patrol_segments" not in ev and as_waypoint.events[0]["patrol_segments"] == [
        "seg-1"
    ]
    assert ev["event_details"]["smart_"] == {
        "waypoint_uuid": w["uuid"],
        "incident_id": "INC-2",
        "incident_type": "incident",
        "observation_uuid": o["uuid"],
        "group_uuid": w["observation_groups"][0]["uuid"],
    }
    same = lambda e: (
        {k: v for k, v in e.items() if k != "patrol_segments"}
        | {
            "event_details": {
                k: v for k, v in e["event_details"].items() if k != "smart_"
            }
        }
    )
    assert same(ev) == same(as_waypoint.events[0]), "the mapping is the waypoint's"
    assert (
        ev["id"] == er_id(ns, "event", o["uuid"])
        and ev["time"] == "2021-06-02T09:00:00+01:00"
    )
    assert ev["reported_by"] == {
        "id": "s-observer",
        "content_type": "observations.subject",
    }
    # several observations: a collection named for the incident
    many = build_waypoint(
        b,
        b.incidents[0],
        None,
        ns,
        Resolver(
            {},
            {},
            {},
            {
                o["category_hkey"]: "t1"
                for g in b.incidents[0]["observation_groups"]
                for o in g["observations"]
            },
            "incident_collection",
        ),
        None,
    )
    assert (
        many.parent["title"] == "SMART incident INC-1"
        and "patrol_segments" not in many.parent
    )
    assert all(e["collection"] == {"id": many.parent["id"]} for e in many.events)


def test_incidents_are_imported_with_their_files_and_a_rerun_writes_nothing(tmp_path):
    b = load_bundle(with_incidents(tmp_path))
    api = site(b)
    seen = []
    res = run(api, b, tmp_path, skip_tracks=True, progress=seen.append)
    assert res.exit_code == 0, (res.failed, res.incidents_failed)
    assert len(res.incidents_imported) == 3 and res.counts["incidents_imported"] == 3
    mine = [
        e
        for e in api.events.values()
        if (e.get("event_details") or {}).get("smart_", {}).get("incident_id")
    ]
    assert len(mine) == 5, "two observations and their collection, then one each"
    assert all("patrol_segments" not in e for e in mine)
    first = b.incidents[0]
    obs = [o for g in first["observation_groups"] for o in g["observations"]]
    ns = namespace(ENDPOINT, b.ca_uuid)
    assert sorted(
        (i, Path(p).name)
        for i, p in api.files
        if Path(p).name in ("scene.jpg", "ct_photo_0.png")
    ) == sorted(
        [
            (
                er_id(ns, "event", obs[0]["uuid"]),
                "scene.jpg",
            ),  # the incident's own, on its first event
            (er_id(ns, "event", obs[1]["uuid"]), "ct_photo_0.png"),
        ]
    )  # an observation's, on that observation's event
    reported = [e for e in mine if e.get("reported_by")]
    assert len(reported) == 4 and all(
        e["reported_by"]["id"] == "s-observer" for e in reported
    ), "the last has no observer"
    phases = [t["phase"] for t in seen]
    assert phases.index("incidents") > phases.index("events") and seen[-1] == {
        **seen[-1],
        "phase": "incidents",
        "total": 3,
        "done": 3,
        "failed": 0,
    }
    # again: the ledger has them, and nothing is sent
    before = (
        len(api.events),
        len(api.files),
        api.calls["create_events"],
        api.calls["create_event"],
    )
    again = run(api, b, tmp_path, skip_tracks=True)
    assert (
        len(api.events),
        len(api.files),
        api.calls["create_events"],
        api.calls["create_event"],
    ) == before
    assert (
        again.counts["incidents_already_imported"] == 3
        and len(again.incidents_imported) == 3
    )


def test_a_bundle_of_incidents_alone_is_imported(tmp_path):
    b = load_bundle(with_incidents(tmp_path, patrols=False))
    api = site(b)
    res = run(api, b, tmp_path)
    assert (
        res.exit_code == 0
        and len(res.incidents_imported) == 3
        and api.patrols == {}
        and res.imported == []
    )


def test_without_the_ledger_events_already_on_the_site_are_kept_not_doubled(tmp_path):
    b = load_bundle(with_incidents(tmp_path))
    api = site(b)
    run(api, b, tmp_path, skip_tracks=True)
    events, files = dict(api.events), list(api.files)
    (tmp_path / "ledger.json").unlink()
    res = run(api, b, tmp_path, skip_tracks=True)
    assert res.exit_code == 0 and len(res.incidents_imported) == 3
    assert api.events.keys() == events.keys() and api.files == files, (
        "read back, and their files left as they are"
    )


def test_an_incident_earthranger_rejects_fails_alone(tmp_path):
    b = load_bundle(with_incidents(tmp_path))
    api = site(b)
    ns = namespace(ENDPOINT, b.ca_uuid)
    bad = b.incidents[1]
    api.reject_event = er_id(
        ns, "event", bad["observation_groups"][0]["observations"][0]["uuid"]
    )
    real_single = api.create_event

    def single(e):
        if e["id"] == api.reject_event:
            from erclient.er_errors import ERClientException

            raise ERClientException("x\n\t 400 from ER. Message: invalid")
        return real_single(e)

    api.create_event = single
    api.get_event = lambda i: api.events.get(i)
    res = run(api, b, tmp_path, skip_tracks=True)
    assert (
        res.exit_code == 1
        and list(res.incidents_failed) == [bad["uuid"]]
        and "rejected" in res.incidents_failed[bad["uuid"]]
    )
    assert sorted(res.incidents_imported) == sorted(
        w["uuid"] for w in b.incidents if w is not bad
    )
    led = ImportLedger(tmp_path / "ledger.json", "site|ca")
    assert not led.incident_done(bad["uuid"]) and led.incident_done(
        b.incidents[0]["uuid"]
    )


def test_which_incidents_a_run_is_for(tmp_path):
    from datetime import date

    b = load_bundle(with_incidents(tmp_path))
    ids = lambda **kw: [w["id"] for w in select_incidents(b, ImportOptions(**kw))]
    assert ids() == ["INC-1", "INC-2", "INC-3"]
    assert ids(since=date(2021, 6, 2)) == ["INC-2", "INC-3"] and ids(
        until=date(2021, 6, 1)
    ) == ["INC-1"]
    assert ids(skip_incidents=True) == [] and ids(skip_events=True) == []
    assert ids(patrols=("P-1",)) == [], "naming patrols asks for those patrols"
    api = site(b)
    res = run(api, b, tmp_path, skip_tracks=True, limit=1)
    assert len(res.incidents_imported) == 1 and len(res.imported) == 1, (
        "--limit counts each kind still to do"
    )
    assert (
        len(run(api, b, tmp_path, skip_tracks=True, limit=1).incidents_imported) == 2
    ), "and the next run moves on"


def test_an_incident_with_no_time_is_not_sent(tmp_path):
    d = with_incidents(tmp_path)
    doc = json.loads((d / "incidents.json").read_text())
    doc["incidents"][0]["time"] = None
    (d / "incidents.json").write_text(json.dumps(doc))
    b = load_bundle(d)
    res = run(site(b), b, tmp_path, skip_tracks=True)
    assert (
        list(res.incidents_failed) == [b.incidents[0]["uuid"]]
        and "no time" in res.incidents_failed[b.incidents[0]["uuid"]]
    )
    assert len(res.incidents_imported) == 2


def test_who_recorded_an_incident_gets_a_subject_and_preflight_names_those_without(
    tmp_path,
):
    b = load_bundle(with_incidents(tmp_path))
    assert OBSERVER in {s.smart_member_id for s in build_subjects(b)}, (
        "though never a patrol member"
    )
    assert OBSERVER not in {
        s.smart_member_id
        for s in build_subjects(load_bundle(to_v2(FIXTURE, tmp_path / "v2")))
    }

    class Ctx:
        bundle = b
        cache = {
            "subjects_by_member": {
                OBSERVER: {"id": "s-observer"},
                **{m: {"id": m} for m in b.member_uuids()},
            }
        }

    from er_smart_sync import preflight

    real = preflight.subjects_by_member
    preflight.subjects_by_member = lambda ctx: ctx.cache["subjects_by_member"]
    try:
        findings = check_observers(Ctx())
    finally:
        preflight.subjects_by_member = real
    listed = [x for f in findings for x in f.examples]
    assert any(x.startswith("incident INC-3:") for x in listed) and not any(
        x.startswith("incident INC-1:") for x in listed
    )


def test_the_ledger_keeps_incidents_apart_from_patrols(tmp_path):
    led = ImportLedger(tmp_path / "l.json", "k")
    led.done("p1", "patrol")
    led.add_incident_attached("i1", "e1")
    assert not led.incident_done("i1") and led.incident_attached("i1") == {"e1"}
    led.mark_incidents(["i1", "i2"])
    again = ImportLedger(tmp_path / "l.json", "k")
    assert (
        again.incidents_done() == {"i1", "i2"}
        and again.incident_attached("i1") == set()
    )
    assert set(json.loads((tmp_path / "l.json").read_text())["k"]["patrols"]) == {"p1"}


def test_a_category_only_incidents_use_is_mapped_to_its_event_type(tmp_path):
    """Found on real data: every category of a conservation area that records
    incidents and no patrols went unmapped, and no event was written."""
    from er_smart_sync.preflight import (
        category_path,
        check_collection_type,
        resolve_event_types,
    )

    d = with_incidents(tmp_path)
    doc = json.loads((d / "incidents.json").read_text())
    for w in doc["incidents"]:
        for g in w["observation_groups"]:
            for o in g["observations"]:
                o["category_hkey"], o["category_key"] = "hwc.croploss.", "hwc.croploss"
    (d / "incidents.json").write_text(json.dumps(doc))
    b = load_bundle(d)
    assert "hwc.croploss." in b.observed_category_hkeys()
    types = [
        {
            "value": f"smart-ca-import_{category_path(h)}",
            "is_active": True,
            "category": "c",
        }
        for h in b.observed_category_hkeys()
    ]
    chosen, _, unmatched, _ = resolve_event_types(b, types, None)
    assert chosen["hwc.croploss."] == "smart-ca-import_hwc_croploss" and unmatched == []
    api = site(b)
    api.event_types = types
    res = run(api, b, tmp_path, skip_tracks=True)
    assert res.counts["observations_unmapped"] == 0
    mine = [
        e
        for e in api.events.values()
        if e["event_type"] == "smart-ca-import_hwc_croploss"
    ]
    assert len(mine) == 4 and res.exit_code == 0
    # and a site with no collection type is told of the incident that needs one
    api.event_types = [t for t in types]
    api.list_event_types = lambda version="v2": types

    class Ctx:
        bundle = load_bundle(with_incidents(tmp_path / "alone", patrols=False))
        event_type_version = "v2"
        api = None

        def once(self, key, build):
            return []

    (finding,) = check_collection_type(Ctx())
    assert finding.count == 1 and finding.examples == [Ctx.bundle.incidents[0]["uuid"]]


def test_a_file_the_bundle_lists_but_does_not_hold_is_fetched_sent_and_removed(
    tmp_path,
):
    """An incident's files can be stored apart from the bundle: far more than fits beside it."""
    d = with_incidents(tmp_path)
    first = json.loads((d / "incidents.json").read_text())["incidents"][0]
    kept = {}
    for f in (d / "attachments" / first["uuid"]).iterdir():
        kept[f.name] = f.read_bytes()
        f.unlink()
    b = load_bundle(d)
    asked, sent = [], {}

    def fetch(a):
        asked.append(a["path"])
        if a["filename"] not in kept:
            return None
        out = tmp_path / "fetched" / a["uuid"] / a["filename"]
        out.parent.mkdir(parents=True, exist_ok=True)  # the folder outlives the copy
        out.write_bytes(kept[a["filename"]])
        return out

    b.attachment_fetcher = fetch
    api = site(b)
    real = api.attach_file

    def attach(event_id, filepath, comment=""):
        sent[Path(filepath).name] = Path(
            filepath
        ).read_bytes()  # read while it is there
        return real(event_id, filepath, comment)

    api.attach_file = attach
    res = run(api, b, tmp_path, skip_tracks=True)
    assert res.exit_code == 0 and sent == kept and res.counts["attachments_posted"] == 2
    mine = [p for p in asked if first["uuid"] in p]
    assert sorted(mine) == sorted(f"attachments/{first['uuid']}/{n}" for n in kept)
    # the demo bundle lists one patrol attachment it never held: asked for too
    assert [p for p in asked if p not in mine] == [OTHER]
    assert not any(p.is_file() for p in (tmp_path / "fetched").rglob("*")), (
        "each copy goes once it is sent"
    )
    # one that cannot be fetched is counted missing, as a file the bundle lacks is
    kept.pop("scene.jpg")
    (tmp_path / "ledger.json").unlink()
    api2 = site(b)
    res = run(api2, b, tmp_path, skip_tracks=True)
    assert (
        res.counts["attachments_missing"] == 2  # with the demo bundle's own
        and res.counts["attachments_posted"] == 1
        and res.exit_code == 0
    )


def test_without_a_fetcher_a_file_the_bundle_lacks_is_missing_as_before(tmp_path):
    d = with_incidents(tmp_path)
    b = load_bundle(d)
    (d / "attachments" / b.incidents[0]["uuid"] / "scene.jpg").unlink()
    res = run(site(b), b, tmp_path, skip_tracks=True)
    assert (
        res.counts["attachments_missing"] == 2 and res.counts["attachments_posted"] == 1
    ), "the one removed here, and the demo bundle's own"


def test_an_incident_is_routed_by_its_model(tmp_path):
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import category_path

    d = with_incidents(tmp_path, patrols=False)
    doc = json.loads((d / "incidents.json").read_text())
    for i, w in enumerate(doc["incidents"]):
        w["configurable_model_uuid"] = (
            "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa" if i == 0 else None
        )
    (d / "incidents.json").write_text(json.dumps(doc))
    b = load_bundle(d)
    cats = sorted(b.observed_category_hkeys())
    types = [
        {"value": f"{p}_{category_path(h)}", "is_active": True}
        for h in cats
        for p in ("base", "herders", "research")
    ]
    api = site(b)
    api.event_types = types
    sets = (
        EventTypeSet(None, "base"),
        EventTypeSet("aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa", "herders"),
        EventTypeSet("bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb", "research"),
    )
    r = run_import(
        api,
        b,
        endpoint=ENDPOINT,
        ledger=ImportLedger(tmp_path / "ledger.json", "site|ca"),
        opts=ImportOptions(timezone="Africa/Libreville", event_type_sets=sets),
        ns=namespace(ENDPOINT, b.ca_uuid),
        importer_version="t",
        report=run_preflight(api, b, checks=[check_event_types], event_type_sets=sets),
    )
    assert not r.incidents_failed and r.counts["events_route_waypoint_model"] >= 1
    first = doc["incidents"][0]["uuid"]
    for e in api.events.values():
        if e["event_type"] == "incident_collection":
            continue
        smart = e["event_details"]["smart_"]
        mine = smart["waypoint_uuid"] == first
        assert e["event_type"].startswith("herders_" if mine else "base_")
        assert smart["event_type_route"] == ("waypoint_model" if mine else "base")


def test_an_incident_whose_observations_are_all_left_out_is_not_written(tmp_path):
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import category_path

    model = "cccccccc-3333-4333-8333-cccccccccccc"
    d = with_incidents(tmp_path, patrols=False)
    doc = json.loads((d / "incidents.json").read_text())
    for i, w in enumerate(doc["incidents"]):
        w["configurable_model_uuid"] = model if i == 0 else None
    (d / "incidents.json").write_text(json.dumps(doc))
    b = load_bundle(d)
    api = site(b)
    api.event_types = [
        {"value": f"base_{category_path(h)}", "is_active": True}
        for h in b.observed_category_hkeys()
    ]
    sets = (EventTypeSet(None, "base"),)
    r = run_import(
        api,
        b,
        endpoint=ENDPOINT,
        ledger=ImportLedger(tmp_path / "ledger.json", "site|ca"),
        opts=ImportOptions(
            timezone="Africa/Libreville", event_type_sets=sets, skip_models=(model,)
        ),
        ns=namespace(ENDPOINT, b.ca_uuid),
        importer_version="t",
        report=run_preflight(
            api,
            b,
            checks=[check_event_types],
            event_type_sets=sets,
            skip_models=(model,),
        ),
    )
    first = doc["incidents"][0]["uuid"]
    assert not r.incidents_failed and first not in r.incidents_imported
    assert len(r.incidents_imported) == len(doc["incidents"]) - 1
    assert r.counts["incidents_left_out"] == 1
    assert all(
        e["event_details"]["smart_"]["waypoint_uuid"] != first
        for e in api.events.values()
        if "smart_" in e.get("event_details", {})
    )
