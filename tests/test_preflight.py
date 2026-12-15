from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock

from er_smart_sync.bundle import load_bundle
from er_smart_sync.event_type_routes import EventTypeSet
from er_smart_sync.preflight import (
    ALL_CHECKS,
    BLOCKING,
    MAX_EXAMPLES,
    WARNING,
    Finding,
    PreflightReport,
    category_path,
    check_bundle_warnings,
    check_choices,
    check_event_types,
    check_feature_flag,
    check_inactive_members,
    check_language,
    check_leg_span,
    check_observers,
    check_patrol_types,
    check_permissions,
    check_segment_schema,
    check_subjects,
    check_teams,
    check_time_coverage,
    check_timezone,
    render_json,
    render_text,
    resolve_event_types,
    run_preflight,
)

FIXTURE = Path(__file__).parent / "fixtures" / "smart_demo_bundle"


def _edited(tmp_path, edit):
    shutil.copytree(FIXTURE, tmp_path / "b")
    for name in ("manifest", "reference", "patrols"):
        f = tmp_path / "b" / f"{name}.json"
        doc = json.loads(f.read_text())
        edit(name, doc)
        f.write_text(json.dumps(doc))
    return load_bundle(tmp_path / "b")


def _codes(findings):
    return [(f.code, f.level) for f in findings]


def test_finding_keeps_every_item_and_text_caps():
    """--json carries every item; the text report shows MAX_EXAMPLES and
    points at --json for the rest."""
    f = Finding.of(
        "x", BLOCKING, "m", "fix", [str(i) for i in range(25)], affected=["p1", "p2"]
    )
    assert f.count == 25 and len(f.examples) == 25
    assert f.affected_patrols == ["p1", "p2"]
    report = PreflightReport(findings=[f], context={})
    text = render_text(report)
    assert text.count("e.g. ") == MAX_EXAMPLES and "15 more (see --json)" in text
    assert len(json.loads(render_json(report))["blocking"][0]["examples"]) == 25


def test_bundle_only_checks_on_the_demo(tmp_path):
    b = load_bundle(FIXTURE)
    report = run_preflight(
        MagicMock(),
        b,
        checks=[
            check_leg_span,
            check_time_coverage,
            check_timezone,
            check_language,
            check_bundle_warnings,
        ],
    )
    codes = _codes(report.findings)
    assert (
        "timezone",
        WARNING,
    ) in codes  # the demo's zone was inferred and none was asserted
    assert ("leg_span", WARNING) not in codes and (
        "time_coverage",
        WARNING,
    ) not in codes
    assert report.exit_code == 0


def test_timezone_assertion(tmp_path):
    b = load_bundle(FIXTURE)
    name = b.manifest.timezone["name"]
    assert check_timezone_codes(b, name) == []
    assert check_timezone_codes(b, "Europe/Paris") == [("timezone", BLOCKING)]


def check_timezone_codes(b, tz):
    return _codes(
        run_preflight(MagicMock(), b, timezone=tz, checks=[check_timezone]).findings
    )


def test_leg_span_time_coverage_language_and_warnings(tmp_path):
    def edit(name, doc):
        if name == "patrols":
            doc["patrols"][0]["legs"][0]["placeholder_dates"] = True
        if name == "manifest":
            doc["time_coverage"]["date_only"] = 3
            doc["languages"] = [
                {"code": "en", "default": True, "labels": 400, "missing": 70}
            ]
            doc["warnings"] = [
                f"attachment {i} is not in the extracted filestore" for i in range(30)
            ]

    b = _edited(tmp_path, edit)
    report = run_preflight(
        MagicMock(),
        b,
        checks=[
            check_leg_span,
            check_time_coverage,
            check_language,
            check_bundle_warnings,
        ],
    )
    by = {f.code: f for f in report.findings}
    assert by["leg_span"].level == WARNING and by["leg_span"].count == 1
    assert by["leg_span"].affected_patrols == [b.patrols[0]["uuid"]]
    assert by["time_coverage"].count == 3 and "whole day" in by["time_coverage"].message
    assert by["language"].count == 70 and "en" in by["language"].message
    assert by["bundle_warnings"].count == 30


def test_a_failing_check_does_not_hide_the_others():
    b = load_bundle(FIXTURE)

    def boom(ctx):
        raise RuntimeError("ER said 500")

    report = run_preflight(MagicMock(), b, checks=[boom, check_timezone])
    codes = _codes(report.findings)
    assert ("check_failed", BLOCKING) in codes and ("timezone", WARNING) in codes
    failed = next(f for f in report.findings if f.code == "check_failed")
    assert "boom" in failed.message and "ER said 500" in failed.message
    assert report.exit_code == 2


def test_examples_are_capped_but_affected_is_complete(tmp_path):
    def edit(name, doc):
        if name == "patrols":
            for p in doc["patrols"]:
                for leg in p["legs"]:
                    leg["placeholder_dates"] = True

    b = _edited(tmp_path, edit)
    report = run_preflight(MagicMock(), b, checks=[check_leg_span])
    (f,) = report.findings
    assert f.count == sum(len(p["legs"]) for p in b.patrols)
    assert sorted(f.affected_patrols) == sorted(p["uuid"] for p in b.patrols)
    assert report.blocked_patrols == set()  # a warning never blocks a patrol


from er_smart_sync.smart_to_er_patrol_schema import (  # noqa: E402
    build_patrol_types,
    build_segment_schema,
)


class SiteFake:
    """The site as preflight reads it."""

    def __init__(
        self,
        bundle,
        *,
        flag=True,
        me=None,
        types=None,
        schema=None,
        choices=None,
        resolved=None,
        subjects=None,
        groups=None,
        event_types=None,
    ):
        self.flag = flag
        self.me = me if me is not None else {"is_superuser": True, "permissions": {}}
        self.types = (
            types
            if types is not None
            else {
                p.value: {"value": p.value, "is_active": True}
                for p in build_patrol_types(bundle)
            }
        )
        self.schema = schema if schema is not None else build_segment_schema(bundle)
        self.choices = choices or {}
        self.resolved = (
            resolved
            if resolved is not None
            else {"members": [], "assets": [], "teams": []}
        )
        self.subjects = subjects or []
        self.groups = groups or {}
        self.event_types = event_types or []
        # event type value -> its JSON schema, for the types whose schema is read
        self.event_type_schemas: dict = {}
        self.er = MagicMock()

    def patrol_schemas_enabled(self):
        return self.flag

    def get_me(self):
        return self.me

    def get_patrol_type(self, value):
        return self.types.get(value)

    def get_segment_schema(self):
        return self.schema if self.flag else None

    def get_patrol_config(self):
        return (
            {
                "members": [{"id": g} for g in self.groups],
                "teams": (
                    self.config_teams
                    if getattr(self, "config_teams", None) is not None
                    else self.resolved["teams"]
                ),
            }
            if self.flag
            else None
        )

    def get_patrol_config_resolved(self):
        return self.resolved if self.flag else None

    def list_subjects(self):
        return list(self.subjects)

    def group_subject_ids(self, gid):
        return set(self.groups.get(gid, ()))

    def list_event_types(self, version="v2"):
        return list(self.event_types)

    def event_type_schema(self, value, version="v2"):
        return self.event_type_schemas.get(value)

    def choice_records(self, field):
        return [
            {"value": v, "is_active": a} for v, a in self.choices.get(field, {}).items()
        ]


def test_flag_off_reports_once():
    b = load_bundle(FIXTURE)
    report = run_preflight(
        SiteFake(b, flag=False),
        b,
        checks=[
            check_feature_flag,
            check_patrol_types,
            check_segment_schema,
            check_choices,
        ],
    )
    assert _codes(report.findings) == [("feature_flag", BLOCKING)]
    assert "patrol_schemas" in report.findings[0].fix


def test_permissions():
    b = load_bundle(FIXTURE)
    assert run_preflight(SiteFake(b), b, checks=[check_permissions]).findings == []
    me = {
        "is_superuser": False,
        "permissions": {"patrol": ["view"], "event": ["add", "change"]},
    }
    (f,) = run_preflight(SiteFake(b, me=me), b, checks=[check_permissions]).findings
    assert f.code == "permissions" and f.level == BLOCKING
    assert "patrol: add" in f.examples and "eventrelatedsegments: add" in f.examples


def test_patrol_types_missing_and_inactive():
    b = load_bundle(FIXTURE)
    plans = build_patrol_types(b)
    types = {plans[0].value: {"value": plans[0].value, "is_active": False}}
    (f,) = run_preflight(
        SiteFake(b, types=types), b, checks=[check_patrol_types]
    ).findings
    assert f.code == "patrol_types" and f.level == BLOCKING and f.count == len(plans)
    assert any("inactive" in e for e in f.examples) and any(
        "missing" in e for e in f.examples
    )
    assert set(f.affected_patrols) == {
        p["uuid"] for p in b.patrols
    }  # every demo patrol uses one of them


def test_segment_schema_missing_and_deprecated_fields():
    b = load_bundle(FIXTURE)
    schema = build_segment_schema(b)
    del schema["json"]["properties"]["mandate"]
    schema["json"]["properties"]["armed"]["deprecated"] = True
    (f,) = run_preflight(
        SiteFake(b, schema=schema), b, checks=[check_segment_schema]
    ).findings
    assert f.code == "segment_schema" and f.level == BLOCKING
    assert sorted(f.examples) == ["armed (deprecated)", "mandate (missing)"]


def test_choices_used_by_patrols(monkeypatch):
    b = load_bundle(FIXTURE)
    site = SiteFake(b, choices={"patrol_mandate": {}, "patrol_class": {"ground": True}})
    monkeypatch.setattr(
        "er_smart_sync.preflight._choice_records",
        lambda ctx, field: site.choice_records(field),
    )
    (f,) = run_preflight(site, b, checks=[check_choices]).findings
    assert f.code == "choices" and f.level == WARNING
    assert any(e.startswith("patrol_mandate:") for e in f.examples)
    assert not any(e.startswith("patrol_class:") for e in f.examples)


def _subject(sid, member, active=True):
    return {
        "id": sid,
        "name": sid,
        "is_active": active,
        "additional": {"smart_member_id": member},
    }


def test_inactive_and_off_roster_members():
    b = load_bundle(FIXTURE)
    members = sorted(b.member_uuids())
    subjects = [_subject(f"s{i}", m) for i, m in enumerate(members)]
    subjects[0]["is_active"] = False  # retired, still in the configured group
    subjects[1]["is_active"] = False  # retired and out of every group
    on_roster = [
        {"id": s["id"], "is_active": True} for s in subjects[3:]
    ]  # s2 is active but off the roster
    site = SiteFake(
        b,
        subjects=subjects,
        resolved={"members": on_roster, "assets": [], "teams": []},
        groups={"g1": {"s0"} | {s["id"] for s in subjects[3:]}},
    )
    report = run_preflight(site, b, checks=[check_subjects, check_inactive_members])
    by = {(f.code, f.level): f for f in report.findings}
    assert (
        by[("subjects", BLOCKING)].count == 1
        and "s2" in by[("subjects", BLOCKING)].examples[0]
    )
    assert by[("inactive_members", WARNING)].count == 2
    assert "reactivat" in by[("inactive_members", WARNING)].fix
    assert (
        by[("inactive_members", BLOCKING)].count == 1
        and "s1" in by[("inactive_members", BLOCKING)].examples[0]
    )


def test_member_without_subject_is_blocking():
    b = load_bundle(FIXTURE)
    report = run_preflight(SiteFake(b, subjects=[]), b, checks=[check_subjects])
    (f,) = report.findings
    assert f.code == "subjects" and f.count == len(b.member_uuids())
    assert set(f.affected_patrols) == {
        p["uuid"] for p in b.patrols if any(leg["members"] for leg in p["legs"])
    }


def test_teams():
    b = load_bundle(FIXTURE)
    (req_uuid,) = b.patrol_team_uuids()
    name = f"SMART team {req_uuid[:8]}"
    ok = {
        "members": [],
        "assets": [],
        "teams": [{"value": "x", "display": name, "is_active": True}],
    }
    assert (
        run_preflight(SiteFake(b, resolved=ok), b, checks=[check_teams]).findings == []
    )
    (f,) = run_preflight(SiteFake(b), b, checks=[check_teams]).findings
    assert f.code == "teams" and f.level == BLOCKING and name in f.examples[0]
    assert set(f.affected_patrols) == {
        p["uuid"] for p in b.patrols if p.get("team_uuid")
    }


def _observed(b):
    return sorted(
        {
            o["category_hkey"]
            for p in b.patrols
            for leg in p["legs"]
            for w in leg["waypoints"]
            for g in w["observation_groups"]
            for o in g["observations"]
        }
    )


def test_category_path():
    assert category_path("threats.charcoal.") == "threats_charcoal"
    assert category_path("Animals.LiveAnimals") == "animals_liveanimals"


def test_event_types_all_present_and_map_kept():
    b = load_bundle(FIXTURE)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in _observed(b)
    ]
    ctx_report = run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_event_types]
    )
    assert ctx_report.findings == []


def test_missing_event_types_block_the_patrols_that_use_them():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed[1:]
    ]
    (f,) = run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_event_types]
    ).findings
    assert (
        f.code == "event_types"
        and f.level == BLOCKING
        and f.count == 1
        and observed[0] in f.examples[0]
    )
    assert f.affected_patrols and all(isinstance(p, str) for p in f.affected_patrols)


def test_ambiguous_event_types_need_a_prefix():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed
    ]
    ets.append({"value": f"{CM_UUID}_{category_path(observed[0])}", "is_active": True})
    (f,) = run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_event_types]
    ).findings
    assert (
        f.code == "event_types"
        and f.level == BLOCKING  # no silent pick: the import would lack a type
        and "--event-type-prefix" in f.fix
        and f.affected_patrols
    )
    assert (
        run_preflight(
            SiteFake(b, event_types=ets),
            b,
            event_type_prefix="smart-ca-import",
            checks=[check_event_types],
        ).findings
        == []
    )
    chosen, ambiguous, unmatched, _ = resolve_event_types(b, ets, "smart-ca-import")
    assert (
        chosen[observed[0]] == f"smart-ca-import_{category_path(observed[0])}"
        and not ambiguous
        and not unmatched
    )


def test_render_text_and_json():
    b = load_bundle(FIXTURE)
    report = run_preflight(
        SiteFake(b, flag=False), b, checks=[check_feature_flag, check_timezone]
    )
    text = render_text(report)
    assert text.splitlines()[0].startswith(
        "Patrol preflight for Example Conservation Area (SMART)"
    )
    assert (
        "BLOCKING" in text
        and "[feature_flag]" in text
        and "fix:" in text
        and "WARNING" in text
    )
    assert "import-patrols will refuse to run" in text
    doc = json.loads(render_json(report))
    assert doc["exit_code"] == 2 and doc["blocking"][0]["code"] == "feature_flag"
    assert len(doc["blocking"][0]["affected_patrols"]) == len(b.patrols)


def test_all_checks_are_read_only():
    """Every check against a MagicMock client: no write method is ever called."""
    from er_smart_sync.er_patrol_api import ERPatrolAPI

    b = load_bundle(FIXTURE)
    client = MagicMock()
    client._get.return_value = {
        "preview_features": {"patrol_schemas": True},
        "is_superuser": True,
    }
    client.get_subjects.return_value = []
    client.get_event_types.return_value = []
    run_preflight(ERPatrolAPI(client), b, checks=ALL_CHECKS)
    written = [
        c
        for c in client.method_calls
        if c[0].startswith(
            ("post_", "patch_", "_post", "_patch", "_put", "delete_", "add_")
        )
    ]
    assert written == []


# ── review fixes ─────────────────────────────────────────────────

CM_UUID = "3b4cc64a-dcef-4422-9a44-00bce2a58901"


def test_prefix_separates_file_and_cm_pushes():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed
    ]
    ets += [
        {"value": f"smart-ca-import_{CM_UUID}_{category_path(h)}", "is_active": True}
        for h in observed
    ]
    chosen, ambiguous, unmatched, _ = resolve_event_types(b, ets, None)
    assert len(ambiguous) == len(observed) and not chosen
    chosen, ambiguous, unmatched, _ = resolve_event_types(b, ets, "smart-ca-import")
    assert not ambiguous and not unmatched
    assert all(v == f"smart-ca-import_{category_path(h)}" for h, v in chosen.items())
    chosen, ambiguous, unmatched, _ = resolve_event_types(
        b, ets, f"smart-ca-import_{CM_UUID}"
    )
    assert not ambiguous and all(CM_UUID in v for v in chosen.values())


def test_no_silent_pick_of_a_longer_path():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    target = observed[0]  # e.g. animals.bushmeat.
    others = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed[1:]
    ]
    wrong = {
        "value": f"smart-ca-import_animals_{category_path(target)}",
        "is_active": True,
    }
    chosen, ambiguous, unmatched, _ = resolve_event_types(b, others + [wrong], None)
    assert target in unmatched and target not in chosen


def test_split_variants_get_their_own_finding():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed[1:]
    ]
    ets.append(
        {
            "value": f"smart-ca-import_{CM_UUID}_{category_path(observed[0])}"
            "_ranger_form_0a1b2c3d",
            "is_active": True,
        }
    )
    _, _, unmatched, variants = resolve_event_types(b, ets, None)
    assert observed[0] in variants and observed[0] not in unmatched
    findings = run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_event_types]
    ).findings
    (f,) = findings
    assert f.level == BLOCKING
    # a consolidated type names its fields section_N_<key>; import-patrols
    # writes raw attribute keys, so consolidate mode is not a fix
    assert "--cm-variant-mode" not in f.fix and "--allow-blocking" in f.fix


def test_unmatched_fix_names_every_cause():
    b = load_bundle(FIXTURE)
    (f,) = run_preflight(
        SiteFake(b, event_types=[]), b, checks=[check_event_types]
    ).findings
    assert "parent" in f.fix and "inactive" in f.fix and "category permission" in f.fix


def test_permissions_follow_what_das_enforces():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {
            "value": f"smart-ca-import_{category_path(h)}",
            "is_active": True,
            "category": "smartdemo",
        }
        for h in observed
    ]
    me = {
        "is_superuser": False,
        "permissions": {
            "patrol": ["add", "change", "view"],
            "eventrelatedsegments": ["add"],
            "smartdemo": ["add", "view"],
        },
    }
    assert (
        run_preflight(
            SiteFake(b, me=me, event_types=ets), b, checks=[check_permissions]
        ).findings
        == []
    )
    me["permissions"].pop("smartdemo")
    (f,) = run_preflight(
        SiteFake(b, me=me, event_types=ets), b, checks=[check_permissions]
    ).findings
    assert f.examples == ["smartdemo: add (event category)"]


def test_inactive_team_is_reported_as_inactive():
    b = load_bundle(FIXTURE)
    (req_uuid,) = b.patrol_team_uuids()
    name = f"SMART team {req_uuid[:8]}"
    site = SiteFake(b)
    site.config_teams = [{"value": "t", "display": name, "is_active": False}]
    (f,) = run_preflight(site, b, checks=[check_teams]).findings
    assert "inactive" in f.examples[0]


def test_inactive_event_type_resolves_with_a_warning():
    """datamodel --bundle creates inactive types for parent or retired
    categories; das accepts events against them."""
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed[1:]
    ]
    ets.append(
        {"value": f"smart-ca-import_{category_path(observed[0])}", "is_active": False}
    )
    chosen, ambiguous, unmatched, _ = resolve_event_types(b, ets, None)
    assert chosen[observed[0]] == f"smart-ca-import_{category_path(observed[0])}"
    (f,) = run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_event_types]
    ).findings
    assert f.level == WARNING and observed[0] in f.examples[0]


def test_active_event_type_wins_over_inactive():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed
    ]
    ets.append({"value": f"{CM_UUID}_{category_path(observed[0])}", "is_active": False})
    chosen, ambiguous, _, _ = resolve_event_types(b, ets, None)
    assert not ambiguous and chosen[observed[0]].startswith("smart-ca-import_")


def _patrols_observing(b, hkey):
    return sorted(
        {
            p["uuid"]
            for p in b.patrols
            for leg in p["legs"]
            for w in leg["waypoints"]
            for g in w["observation_groups"]
            for o in g["observations"]
            if o.get("category_hkey") == hkey
        }
    )


def test_site_wide_blocker_blocks_every_patrol():
    b = load_bundle(FIXTURE)
    report = run_preflight(
        SiteFake(b), b, timezone="Europe/Paris", checks=[check_timezone]
    )
    assert report.blocking and report.blocked_patrols == {p["uuid"] for p in b.patrols}
    assert "skip the 0" not in render_text(report)


def test_report_carries_the_event_type_map():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed
    ]
    report = run_preflight(SiteFake(b, event_types=ets), b, checks=[check_event_types])
    assert report.event_types_map[observed[0]] == (
        f"smart-ca-import_{category_path(observed[0])}"
    )
    doc = json.loads(render_json(report))
    assert doc["event_types_map"] == report.event_types_map


def test_category_permission_blocks_only_its_patrols():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    target = observed[0]
    ets = [
        {
            "value": f"smart-ca-import_{category_path(h)}",
            "is_active": True,
            "category": "cat_a" if h == target else "cat_b",
        }
        for h in observed
    ]
    me = {
        "is_superuser": False,
        "permissions": {
            "patrol": ["add", "change", "view"],
            "eventrelatedsegments": ["add"],
            "cat_b": ["add"],
        },
    }
    (f,) = run_preflight(
        SiteFake(b, me=me, event_types=ets), b, checks=[check_permissions]
    ).findings
    assert f.examples == ["cat_a: add (event category)"]
    assert f.affected_patrols == _patrols_observing(b, target)
    assert len(f.affected_patrols) < len(b.patrols)


def test_collection_type_warning():
    from er_smart_sync.preflight import check_collection_type

    b = load_bundle(FIXTURE)
    ets = [{"value": "x", "is_active": True, "is_collection": False}]
    (f,) = run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_collection_type]
    ).findings
    assert f.code == "collection_type" and f.level == WARNING and f.count == 18
    ets.append({"value": "other_collection", "is_active": True, "is_collection": True})
    (f,) = run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_collection_type]
    ).findings
    assert "incident_collection" in f.fix
    ets.append(
        {"value": "incident_collection", "is_active": True, "is_collection": True}
    )
    assert (
        run_preflight(
            SiteFake(b, event_types=ets), b, checks=[check_collection_type]
        ).findings
        == []
    )


def test_observers_warns_only_when_nobody_can_be_said_to_have_reported(tmp_path):
    """The fixture's observations name no observer, but every leg has members with
    subjects, so each event is reported by the leg's leader: no finding. A leg with
    no members leaves its observations unreported, and that is reported."""
    b = load_bundle(FIXTURE)
    api = MagicMock()  # the site has a subject for every member
    api.list_subjects.return_value = [
        {"id": f"s{i}", "additional": {"smart_member_id": m}}
        for i, m in enumerate(sorted(b.member_uuids()))
    ]
    assert run_preflight(api, b, checks=[check_observers]).findings == []

    def edit(name, doc):
        if name == "patrols":
            doc["patrols"][0]["legs"][0]["members"] = []

    b2 = _edited(tmp_path, edit)
    (f,) = run_preflight(api, b2, checks=[check_observers]).findings
    n = sum(
        len(g["observations"])
        for w in b2.patrols[0]["legs"][0]["waypoints"]
        for g in w["observation_groups"]
    )
    assert f.code == "observers" and f.level == WARNING and f.count == n and n > 0
    assert f.affected_patrols == [b2.patrols[0]["uuid"]]


# ── POLYGON attributes ────────────────────────────────────────────

_SQUARE = [[11.0, -0.2], [11.001, -0.2], [11.001, -0.199], [11.0, -0.199], [11.0, -0.2]]


def _with_polygons(tmp_path, hkey, value):
    """The fixture, each observation of `hkey` given a POLYGON attribute."""

    def edit(name, doc):
        if name != "patrols":
            return
        for p in doc["patrols"]:
            for leg in p["legs"]:
                for w in leg["waypoints"]:
                    for g in w["observation_groups"]:
                        for o in g["observations"]:
                            if o.get("category_hkey") == hkey:
                                o["attributes"].append(
                                    {
                                        "key": "boundary",
                                        "type": "POLYGON",
                                        "value": value,
                                    }
                                )

    return _edited(tmp_path, edit)


def _site_types(observed, polygon=()):
    return [
        {
            "value": f"smart-ca-import_{category_path(h)}",
            "is_active": True,
            **(
                {"geometry_type": "Polygon"}
                if h in polygon
                else {"geometry_type": "Point"}
            ),
        }
        for h in observed
    ]


def test_report_names_the_polygon_event_types_of_the_site():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    ets = _site_types(observed, polygon=observed[:1])
    report = run_preflight(SiteFake(b, event_types=ets), b, checks=[check_event_types])
    assert report.polygon_event_types == {
        f"smart-ca-import_{category_path(observed[0])}"
    }
    doc = json.loads(render_json(report))
    assert doc["polygon_event_types"] == sorted(report.polygon_event_types)


def test_a_polygon_recorded_for_a_point_event_type_is_a_warning(tmp_path):
    hkey = _observed(load_bundle(FIXTURE))[0]
    b = _with_polygons(tmp_path, hkey, {"type": "Polygon", "coordinates": [_SQUARE]})
    observed = _observed(b)
    n = sum(
        1
        for w in b.waypoints()
        for g in w["observation_groups"]
        for o in g["observations"]
        if o.get("category_hkey") == hkey
    )
    (f,) = run_preflight(
        SiteFake(b, event_types=_site_types(observed)), b, checks=[check_event_types]
    ).findings
    assert (f.code, f.level) == ("event_types", WARNING)
    assert "polygon" in f.message and str(n) in f.message
    assert f.examples == [f"{hkey}: smart-ca-import_{category_path(hkey)} ({n})"]
    assert f.affected_patrols == _patrols_observing(b, hkey)
    # the site's type is a polygon: every polygon is imported
    polygon_site = SiteFake(b, event_types=_site_types(observed, polygon=[hkey]))
    assert not run_preflight(polygon_site, b, checks=[check_event_types]).findings


def test_a_polygon_attribute_with_no_shape_is_not_a_warning(tmp_path):
    hkey = _observed(load_bundle(FIXTURE))[0]
    b = _with_polygons(tmp_path, hkey, None)
    ets = _site_types(_observed(b))
    assert not run_preflight(
        SiteFake(b, event_types=ets), b, checks=[check_event_types]
    ).findings


def _count(b, hkey):
    return sum(
        1
        for w in b.waypoints()
        for g in w["observation_groups"]
        for o in g["observations"]
        if o.get("category_hkey") == hkey
    )


def test_point_only_observations_of_a_polygon_type_are_a_warning():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    hkey, n = observed[0], _count(b, observed[0])
    site = SiteFake(b, event_types=_site_types(observed, polygon=[hkey]))
    (f,) = run_preflight(site, b, checks=[check_event_types]).findings
    assert (f.code, f.level) == ("event_types", WARNING)
    assert f.message.startswith(f"{n} observation(s) of a polygon event type")
    assert "not a polygon" not in f.message and "triangle" in f.fix
    assert f.examples == [
        f"{hkey}: smart-ca-import_{category_path(hkey)} ({n} with a point only)"
    ]
    assert f.affected_patrols == _patrols_observing(b, hkey)


def test_a_smart_shape_that_is_not_a_polygon_is_named_in_the_same_warning(tmp_path):
    hkey = _observed(load_bundle(FIXTURE))[0]
    # three points, two of them distinct: a line there and back
    line = {
        "type": "MultiPolygon",
        "coordinates": [[[[11.0, -0.2], [11.001, -0.2], [11.0, -0.2]]]],
    }
    b = _with_polygons(tmp_path, hkey, line)
    observed, n = _observed(b), _count(b, hkey)
    site = SiteFake(b, event_types=_site_types(observed, polygon=[hkey]))
    (f,) = run_preflight(site, b, checks=[check_event_types]).findings
    assert f.level == WARNING and f"({n} of them because the SMART shape" in f.message
    assert f.examples == [
        f"{hkey}: smart-ca-import_{category_path(hkey)} "
        f"(0 with a point only, {n} whose SMART shape was not a polygon)"
    ]
    # on a point type nothing is lost: there was no polygon to leave out
    assert not run_preflight(
        SiteFake(b, event_types=_site_types(observed)), b, checks=[check_event_types]
    ).findings


# ── variants of one category: the widest one takes its observations ──


def _field(ref=None, *, deprecated=False, title="T"):
    f = {"type": "string", "title": title, "description": "", "deprecated": deprecated}
    if ref:
        f["anyOf"] = [{"$ref": f"/api/v2.0/schemas/choices.json?field={ref}"}]
    return f


def _schema(**fields):
    return {"type": "object", "properties": fields}


def test_the_widest_variant_shows_every_field_the_others_show():
    from er_smart_sync.preflight import widest_variant

    injured = _schema(species=_field("sp"), injury=_field("inj"), note=_field())
    sick = _schema(
        note=_field(title="Remarks"),
        species=_field("sp"),
        injury=_field("inj", deprecated=True),
    )
    assert widest_variant(
        {"x_sick_11111111": sick, "x_injured_22222222": injured}, "x"
    ) == ("x_injured_22222222")


def test_no_variant_is_widest_when_each_hides_a_field_the_other_shows():
    from er_smart_sync.preflight import widest_variant

    a = _schema(one=_field(), two=_field(deprecated=True))
    b = _schema(one=_field(deprecated=True), two=_field())
    assert widest_variant({"x_a_11111111": a, "x_b_22222222": b}, "x") is None


def test_no_variant_is_widest_when_one_lacks_a_field():
    from er_smart_sync.preflight import widest_variant

    a = _schema(one=_field(), two=_field())
    b = _schema(one=_field(), three=_field())
    assert widest_variant({"x_a_11111111": a, "x_b_22222222": b}, "x") is None


def test_variants_whose_shared_field_differs_are_not_comparable():
    from er_smart_sync.preflight import widest_variant

    a = _schema(one=_field("list_a"), two=_field())
    b = _schema(one=_field("list_b"))
    assert widest_variant({"x_a_11111111": a, "x_b_22222222": b}, "x") is None


def test_a_field_no_variant_shows_does_not_count():
    from er_smart_sync.preflight import widest_variant

    a = _schema(one=_field(), old=_field(deprecated=True))
    b = _schema(one=_field(), old=_field(deprecated=True))
    assert widest_variant({"x_b_22222222": b, "x_a_11111111": a}, "x") == "x_a_11111111"


def test_equally_wide_variants_prefer_the_form_named_as_the_category():
    from er_smart_sync.preflight import widest_variant

    s = _schema(one=_field())
    head = "smart-ca-import_wildlife_injuredanimal"
    values = {f"{head}_a_form_11111111": s, f"{head}_injured_animal_22222222": s}
    assert widest_variant(values, head) == f"{head}_injured_animal_22222222"
    # no form is named as the category: the first by value
    values = {f"{head}_b_form_22222222": s, f"{head}_a_form_11111111": s}
    assert widest_variant(values, head) == f"{head}_a_form_11111111"


def test_a_variant_whose_schema_cannot_be_read_leaves_none_widest():
    from er_smart_sync.preflight import widest_variant

    assert (
        widest_variant(
            {"x_a_11111111": _schema(one=_field()), "x_b_22222222": None}, "x"
        )
        is None
    )


def _variant_site(b, schemas_of):
    observed = _observed(b)
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed[1:]
    ]
    head = f"smart-ca-import_{CM_UUID}_{category_path(observed[0])}"
    wide, narrow = f"{head}_injured_animal_0a1b2c3d", f"{head}_sick_animal_4e5f6a7b"
    ets += [
        {"value": wide, "display": "Injured Animal", "is_active": True},
        {"value": narrow, "display": "Sick Animal", "is_active": True},
    ]
    site = SiteFake(b, event_types=ets)
    site.event_type_schemas = dict(zip((wide, narrow), schemas_of, strict=True))
    return site, observed[0], wide, narrow


def test_observations_of_a_category_with_variants_go_to_the_widest():
    b = load_bundle(FIXTURE)
    site, hkey, wide, narrow = _variant_site(
        b,
        (
            _schema(species=_field("sp"), injury=_field("inj")),
            _schema(species=_field("sp"), injury=_field("inj", deprecated=True)),
        ),
    )
    report = run_preflight(site, b, checks=[check_event_types])
    (f,) = report.findings
    assert f.level == WARNING and "widest" in f.message
    assert any(wide in e and narrow in e for e in f.examples)
    assert report.event_types_map[hkey] == wide
    assert report.event_type_variants == {hkey: [wide, narrow]}
    assert json.loads(render_json(report))["event_type_variants"] == {
        hkey: [wide, narrow]
    }


def test_variants_with_none_widest_still_block():
    b = load_bundle(FIXTURE)
    site, hkey, wide, narrow = _variant_site(
        b,
        (
            _schema(one=_field(), two=_field(deprecated=True)),
            _schema(one=_field(deprecated=True), two=_field()),
        ),
    )
    report = run_preflight(site, b, checks=[check_event_types])
    (f,) = report.findings
    assert f.level == BLOCKING and hkey not in report.event_types_map
    assert report.event_type_variants == {}


def test_a_point_variant_is_not_the_widest_when_another_takes_a_polygon():
    from er_smart_sync.preflight import widest_variant

    s = _schema(one=_field())
    values = {"x_a_11111111": s, "x_b_22222222": s}
    assert widest_variant(values, "x", {"x_b_22222222"}) == "x_b_22222222"
    # the polygon variant hides a field the point one shows: neither takes all
    hides = _schema(one=_field(deprecated=True))
    assert (
        widest_variant(
            {"x_a_11111111": s, "x_b_22222222": hides}, "x", {"x_b_22222222"}
        )
        is None
    )


def test_recorded_polygons_go_to_the_polygon_variant():
    b = load_bundle(FIXTURE)
    same = _schema(species=_field("sp"))
    site, hkey, wide, narrow = _variant_site(b, (same, same))
    for e in site.event_types:
        if e["value"] == narrow:
            e["geometry_type"] = "Polygon"
    report = run_preflight(site, b, checks=[check_event_types])
    assert report.event_types_map[hkey] == narrow


def test_the_variant_of_a_category_below_is_not_a_variant_of_its_parent():
    from er_smart_sync.preflight import resolve_event_types

    b = load_bundle(FIXTURE)
    observed = _observed(b)
    parent = observed[0]
    below = f"smart-ca-import_{category_path(parent)}_bushmeat_ranger_form_0a1b2c3d"
    ets = [{"value": below, "display": "Ranger form", "is_active": True}]
    _, _, unmatched, variants = resolve_event_types(b, ets, None)
    assert parent in unmatched and parent not in variants
    # the same value is the parent's own when the form is named so
    ets[0]["display"] = "Bushmeat: ranger form"
    _, _, unmatched, variants = resolve_event_types(b, ets, None)
    assert variants[parent] == [below]


def test_a_variant_whose_display_was_renamed_is_not_chosen():
    b = load_bundle(FIXTURE)
    same = _schema(species=_field("sp"))
    site, hkey, wide, narrow = _variant_site(b, (same, same))
    site.event_types[-1]["display"] = "Renamed on the site"
    report = run_preflight(site, b, checks=[check_event_types])
    (f,) = report.findings
    assert f.level == BLOCKING and hkey not in report.event_types_map


def test_the_form_named_as_the_category_wins_when_a_form_holds_its_name():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    path = category_path(observed[0])
    last = path.rsplit("_", 1)[-1]
    head = f"smart-ca-import_{path}"
    other, named = f"{head}_a_{path}_11111111", f"{head}_{last}_22222222"
    ets = [
        {"value": f"smart-ca-import_{category_path(h)}", "is_active": True}
        for h in observed[1:]
    ] + [
        {"value": other, "display": f"A {path}", "is_active": True},
        {"value": named, "display": last, "is_active": True},
    ]
    site = SiteFake(b, event_types=ets)
    same = _schema(one=_field())
    site.event_type_schemas = {other: same, named: same}
    report = run_preflight(site, b, checks=[check_event_types])
    assert report.event_types_map[observed[0]] == named


# ── several event type sets: an observation goes to its model's set ──────

HERDERS, RESEARCH, ELSEWHERE = (
    "aaaaaaaa11114111811100000000aaaa",
    "bbbbbbbb22224222822200000000bbbb",
    "cccccccc33334333833300000000cccc",
)


def _hyphenated(m):
    return f"{m[:8]}-{m[8:12]}-{m[12:16]}-{m[16:20]}-{m[20:]}"


SETS = (
    EventTypeSet(None, "base"),
    EventTypeSet(HERDERS, "herders"),
    EventTypeSet(RESEARCH, "research"),
)


def _routed_bundle(tmp_path, models=(HERDERS, None, ELSEWHERE)):
    """The demo bundle with its waypoints marked in turn with ``models``; a
    None leaves the waypoint as a bundle written before waypoints named one."""

    def edit(name, doc):
        if name != "patrols":
            return
        i = 0
        for p in doc["patrols"]:
            for leg in p["legs"]:
                for w in leg["waypoints"]:
                    m = models[i % len(models)]
                    i += 1
                    if m is not None:
                        w["configurable_model_uuid"] = _hyphenated(m)

    return _edited(tmp_path, edit)


def _pairs(b):
    out = {}
    for w in b.waypoints():
        for g in w["observation_groups"]:
            for o in g["observations"]:
                m = w.get("configurable_model_uuid")
                key = (m.replace("-", "") if m else None, o["category_hkey"])
                out[key] = out.get(key, 0) + 1
    return out


def _set_types(b, base=True):
    """Every observed category in the base set; the first in both models'
    sets, the second in herders' alone, the third in research's alone."""
    o = _observed(b)
    ets = [{"value": f"base_{category_path(h)}"} for h in o] if base else []
    ets += [{"value": f"herders_{category_path(h)}"} for h in o[:2]]
    ets += [{"value": f"research_{category_path(h)}"} for h in (o[0], o[2])]
    return [{**e, "is_active": True} for e in ets], o


def _routed(b, ets, sets=SETS):
    return run_preflight(
        SiteFake(b, event_types=ets),
        b,
        checks=[check_event_types],
        event_type_sets=sets,
    )


def test_routing_resolves_each_set_and_counts_by_rule(tmp_path):
    b = _routed_bundle(tmp_path)
    ets, o = _set_types(b)
    report = _routed(b, ets)
    pairs = _pairs(b)
    assert report.blocking == [] and report.event_types_map == {}
    shared, herders_only, research_only = o[0], o[1], o[2]
    assert report.event_type_routes[(HERDERS, shared)].value == (
        f"herders_{category_path(shared)}"
    )
    assert report.event_type_routes[(HERDERS, shared)].rule == "waypoint_model"
    assert report.event_type_routes[(None, shared)].rule == "base"
    assert report.event_type_routes[(None, herders_only)].rule == "category"
    assert (
        report.event_type_routes[(HERDERS, research_only)]
        == (report.event_type_routes[(None, research_only)])
    )
    expected = [
        {"model": None, "prefix": "base", "waypoint_model": 0, "category": 0},
        {"model": HERDERS, "prefix": "herders", "base": 0},
        {"model": RESEARCH, "prefix": "research", "waypoint_model": 0, "base": 0},
    ]
    expected[0]["base"] = sum(
        n
        for (m, h), n in pairs.items()
        if h not in (herders_only, research_only) and not (m == HERDERS and h == shared)
    )
    expected[1]["waypoint_model"] = sum(
        n for (m, h), n in pairs.items() if m == HERDERS and h in (shared, herders_only)
    )
    expected[1]["category"] = sum(
        n for (m, h), n in pairs.items() if m != HERDERS and h == herders_only
    )
    expected[2]["category"] = sum(
        n for (_, h), n in pairs.items() if h == research_only
    )
    assert report.routing["sets"] == [{**row, "left_out": 0} for row in expected]
    assert report.routing["without_route"] == 0 and report.routing["left_out"] == 0
    assert report.routing["left_out_models"] == []
    assert sum(
        sum(r[k] for k in ("waypoint_model", "category", "base")) for r in expected
    ) == (sum(pairs.values()))
    doc = json.loads(render_json(report))
    assert doc["routing"] == report.routing
    assert {
        "model": HERDERS,
        "category": shared,
        "set": 1,
        "rule": "waypoint_model",
    }.items() <= (
        next(
            r
            for r in doc["event_type_routes"]
            if r["model"] == HERDERS and r["category"] == shared
        ).items()
    )
    assert "by the waypoint's model" in render_text(report)


def test_routing_without_a_base_model_warns_and_does_not_block(tmp_path):
    b = _routed_bundle(tmp_path)
    ets, o = _set_types(b, base=False)
    report = _routed(b, ets, SETS[1:])
    pairs = _pairs(b)
    assert report.blocking == []
    (f,) = [f for f in report.warnings if f.code == "observations_without_route"]
    lost = sum(
        n
        for (m, h), n in pairs.items()
        if h not in (o[1], o[2]) and not (m == HERDERS and h == o[0])
    )
    assert report.routing["without_route"] == lost and str(lost) in f.message
    assert f"{o[3]}: " in " ".join(f.examples) or f.count > len(f.examples)


def test_routing_with_a_base_model_blocks_on_a_category_nothing_has(tmp_path):
    b = _routed_bundle(tmp_path)
    ets, o = _set_types(b)
    ets = [e for e in ets if e["value"] != f"base_{category_path(o[5])}"]
    report = _routed(b, ets)
    (f,) = report.blocking
    assert f.code == "event_types" and "have no active event type" in f.message
    assert f.count == 1 and o[5] in f.examples[0]
    assert not [f for f in report.warnings if f.code == "observations_without_route"]


def test_routing_warns_for_a_model_that_is_not_loaded(tmp_path):
    b = _routed_bundle(tmp_path)
    ets, o = _set_types(b)
    report = _routed(b, ets)
    pairs = _pairs(b)
    (f,) = [f for f in report.warnings if f.code == "observations_of_unloaded_model"]
    (u,) = report.routing["unloaded_models"]
    mine = {h: n for (m, h), n in pairs.items() if m == ELSEWHERE}
    assert u == {
        "model": ELSEWHERE,
        "observations": sum(mine.values()),
        "category": mine.get(o[1], 0) + mine.get(o[2], 0),
        "base": sum(n for h, n in mine.items() if h not in (o[1], o[2])),
        "without_route": 0,
        "left_out": 0,
    }
    assert ELSEWHERE in f.examples[0] and str(u["observations"]) in f.message


def test_routing_reads_an_older_bundle_as_unmarked():
    b = load_bundle(FIXTURE)
    ets, _ = _set_types(b)
    report = _routed(b, ets)
    assert report.blocking == [] and report.routing["unloaded_models"] == []
    assert {m for m, _ in report.event_type_routes} == {None}
    assert {r.rule for r in report.event_type_routes.values()} == {"category", "base"}


def test_sets_and_prefix_together_are_refused():
    b = load_bundle(FIXTURE)
    try:
        run_preflight(MagicMock(), b, event_type_prefix="base", event_type_sets=SETS)
    except ValueError as e:
        assert "not both" in str(e)
    else:
        raise AssertionError("accepted")


def test_the_widest_variant_counts_as_the_sets_event_type(tmp_path):
    b = _routed_bundle(tmp_path, models=(HERDERS,))
    o = _observed(b)
    head = f"herders_{category_path(o[0])}"
    wide, narrow = f"{head}_injured_animal_0a1b2c3d", f"{head}_sick_animal_4e5f6a7b"
    ets = [{"value": f"base_{category_path(h)}", "is_active": True} for h in o] + [
        {"value": wide, "display": "Injured Animal", "is_active": True},
        {"value": narrow, "display": "Sick Animal", "is_active": True},
    ]
    site = SiteFake(b, event_types=ets)
    site.event_type_schemas = {
        wide: _schema(species=_field("sp"), injury=_field("inj")),
        narrow: _schema(species=_field("sp"), injury=_field("inj", deprecated=True)),
    }
    report = run_preflight(site, b, checks=[check_event_types], event_type_sets=SETS)
    assert report.event_type_routes[(HERDERS, o[0])].value == wide
    assert report.event_type_variants == {wide: [wide, narrow]}
    (f,) = report.warnings
    assert "widest" in f.message and wide in f.examples[0]


def test_one_set_resolves_as_it_did_before_the_sets(tmp_path):
    b = _routed_bundle(tmp_path)
    ets, o = _set_types(b)
    report = run_preflight(
        SiteFake(b, event_types=ets),
        b,
        checks=[check_event_types],
        event_type_prefix="base",
    )
    assert (
        report.findings == []
        and report.routing == {}
        and report.event_type_routes == {}
    )
    assert report.event_types_map[o[0]] == f"base_{category_path(o[0])}"
    assert "routing" not in json.loads(render_json(report))


def test_a_skipped_model_and_a_skipped_category_are_left_out_without_a_finding(
    tmp_path,
):
    b = _routed_bundle(tmp_path)
    ets, o = _set_types(b)
    pairs = _pairs(b)
    shared, herders_only = o[0], o[1]
    sets = (
        SETS[0],
        EventTypeSet(HERDERS, "herders", frozenset({herders_only})),
        SETS[2],
    )
    report = run_preflight(
        SiteFake(b, event_types=ets),
        b,
        checks=[check_event_types],
        event_type_sets=sets,
        skip_models=[_hyphenated(ELSEWHERE)],
    )
    assert report.findings == []
    elsewhere = sum(n for (m, _), n in pairs.items() if m == ELSEWHERE)
    bound = sum(
        n for (m, h), n in pairs.items() if h == herders_only and m != ELSEWHERE
    )
    assert elsewhere and bound
    assert report.routing["left_out_models"] == [
        {"model": ELSEWHERE, "observations": elsewhere}
    ]
    assert report.routing["sets"][1]["left_out"] == bound
    assert report.routing["sets"][1]["category"] == 0
    assert report.routing["left_out"] == elsewhere + bound
    assert (
        report.routing["without_route"] == 0 and report.routing["unloaded_models"] == []
    )
    assert report.event_type_routes[(ELSEWHERE, shared)].left_out
    assert report.event_type_routes[(None, herders_only)].left_out
    assert report.event_type_routes[(HERDERS, shared)].value.startswith("herders_")
    doc = json.loads(render_json(report))
    assert {"model": ELSEWHERE, "category": shared, "event_type": None, "set": -1} == {
        k: v
        for k, v in next(
            r
            for r in doc["event_type_routes"]
            if r["model"] == ELSEWHERE and r["category"] == shared
        ).items()
        if k != "rule"
    }
    assert "left out" in render_text(report)


def test_a_category_nothing_has_does_not_block_when_its_observations_are_left_out(
    tmp_path,
):
    b = _routed_bundle(tmp_path, models=(ELSEWHERE,))
    ets, o = _set_types(b)
    ets = [e for e in ets if e["value"] != f"base_{category_path(o[5])}"]
    kw = dict(checks=[check_event_types], event_type_sets=SETS)
    assert run_preflight(SiteFake(b, event_types=ets), b, **kw).blocking
    report = run_preflight(
        SiteFake(b, event_types=ets), b, skip_models=[ELSEWHERE], **kw
    )
    assert report.blocking == [] and report.routing["without_route"] == 0


def test_permissions_cover_the_event_categories_of_every_set_in_use():
    b = load_bundle(FIXTURE)
    observed = _observed(b)
    model = "a" * 32
    # set prefixes of no known shape, as a caller that names its own sets gives
    ets = [
        {"value": f"{p}_{category_path(h)}", "is_active": True, "category": cat}
        for h in observed
        for p, cat in (("base", "cat_base"), ("herders", "cat_herders"))
    ]
    me = {
        "is_superuser": False,
        "permissions": {
            "patrol": ["add", "change", "view"],
            "eventrelatedsegments": ["add"],
            "cat_base": ["add"],
        },
    }
    sets = (EventTypeSet(None, "base"), EventTypeSet(model, "herders"))
    (f,) = run_preflight(
        SiteFake(b, me=me, event_types=ets),
        b,
        checks=[check_permissions],
        event_type_sets=sets,
    ).findings
    # unmarked observations of a category one configurable model has go to it
    assert f.examples == ["cat_herders: add (event category)"] and f.affected_patrols
    # a set no observation goes to asks for nothing
    only_base = (EventTypeSet(None, "base"),)
    assert (
        run_preflight(
            SiteFake(b, me=me, event_types=ets),
            b,
            checks=[check_permissions],
            event_type_sets=only_base,
        ).findings
        == []
    )
    me["permissions"].pop("cat_base")
    (f,) = run_preflight(
        SiteFake(b, me=me, event_types=ets),
        b,
        checks=[check_permissions],
        event_type_sets=only_base,
    ).findings
    assert f.examples == ["cat_base: add (event category)"]


def test_an_inactive_type_in_a_models_set_does_not_take_what_the_base_set_has():
    b = load_bundle(FIXTURE)
    observed = sorted(_observed(b))
    model = "a" * 32
    outside = observed[0]  # not on the model's forms: its type there is inactive
    ets = [{"value": f"base_{category_path(h)}", "is_active": True} for h in observed]
    ets += [
        {"value": f"herders_{category_path(h)}", "is_active": h != outside}
        for h in observed
    ]
    both = (EventTypeSet(None, "base"), EventTypeSet(model, "herders"))
    r = run_preflight(
        SiteFake(b, event_types=ets),
        b,
        checks=[check_event_types],
        event_type_sets=both,
    )
    assert (
        r.event_type_routes[(None, outside)].value == f"base_{category_path(outside)}"
    )
    assert r.event_type_routes[(None, observed[1])].set_index == 1
    # without the base data model it has no route: the model does not have it
    alone = (EventTypeSet(model, "herders"),)
    r = run_preflight(
        SiteFake(b, event_types=ets),
        b,
        checks=[check_event_types],
        event_type_sets=alone,
    )
    assert (None, outside) not in r.event_type_routes
    assert [f.code for f in r.warnings] == ["observations_without_route"]


def test_a_permission_names_only_the_patrols_whose_observations_go_to_that_category(
    tmp_path,
):
    def edit(name, doc):  # one patrol's waypoints were recorded with herders
        if name == "patrols":
            first = next(
                p
                for p in doc["patrols"]
                if any(
                    w["observation_groups"]
                    for leg in p["legs"]
                    for w in leg["waypoints"]
                )
            )
            for leg in first["legs"]:
                for w in leg["waypoints"]:
                    w["configurable_model_uuid"] = _hyphenated(HERDERS)

    b = _edited(tmp_path, edit)
    o = _observed(b)
    ets = [
        {"value": f"{p}_{category_path(h)}", "is_active": True, "category": cat}
        for h in o
        for p, cat in (
            ("base", "cat_base"),
            ("herders", "cat_herders"),
            ("research", "cat_research"),
        )
    ]
    me = {
        "is_superuser": False,
        "permissions": {
            "patrol": ["add", "change", "view"],
            "eventrelatedsegments": ["add"],
            "cat_base": ["add"],
        },
    }
    # every category is on two models' sets: an unmarked waypoint's go to the
    # base set, a waypoint marked with herders to herders'
    (f,) = run_preflight(
        SiteFake(b, me=me, event_types=ets),
        b,
        checks=[check_permissions],
        event_type_sets=SETS,
    ).findings
    # research's set takes nothing: its category is not asked for
    assert f.examples == ["cat_herders: add (event category)"]
    marked = {
        p["uuid"]
        for p in b.patrols
        for leg in p["legs"]
        for w in leg["waypoints"]
        if w.get("configurable_model_uuid") and w["observation_groups"]
    }
    assert len(marked) == 1
    assert set(f.affected_patrols) == marked


def test_a_variant_no_observation_goes_to_asks_for_no_permission():
    b = load_bundle(FIXTURE)
    o = _observed(b)
    ets = [
        {"value": f"base_{category_path(h)}", "is_active": True, "category": "cat_base"}
        for h in o
    ]
    # the model's set has the first category as two forms' variants, neither
    # the widest: not a route, so the base set takes its observations
    ets += [
        {
            "value": f"herders_{category_path(o[0])}_{form}",
            "is_active": True,
            "category": "cat_herders",
        }
        for form in ("ranger_form_0a1b2c3d", "other_form_4e5f6a7b")
    ]
    me = {
        "is_superuser": False,
        "permissions": {
            "patrol": ["add", "change", "view"],
            "eventrelatedsegments": ["add"],
            "cat_base": ["add"],
        },
    }
    sets = (EventTypeSet(None, "base"), EventTypeSet(HERDERS, "herders"))
    r = run_preflight(
        SiteFake(b, me=me, event_types=ets),
        b,
        checks=[check_permissions, check_event_types],
        event_type_sets=sets,
    )
    assert all(x.set_index == 0 for x in r.event_type_routes.values())
    assert [f.code for f in r.findings if f.code == "permissions"] == []
