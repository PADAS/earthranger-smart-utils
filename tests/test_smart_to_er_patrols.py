from pathlib import Path
from zoneinfo import ZoneInfo

from er_smart_sync.bundle import load_bundle
from er_smart_sync.patrol_ids import er_id, namespace
from er_smart_sync.patrol_times import leg_times, tracks_by_day
from er_smart_sync.smart_to_er_patrol_schema import build_patrol_types
from er_smart_sync.smart_to_er_patrols import (
    leg_fallback_subject,
    Resolver,
    build_patrol,
    build_track_batches,
    build_waypoint,
    event_value,
    leg_locations,
    track_member,
)

FIXTURE = Path(__file__).parent / "fixtures" / "smart_demo_bundle"
TZ = ZoneInfo("Africa/Libreville")
NS = namespace("https://site.pamdas.org/api/v1.0", "ca")


def _resolver(b):
    members = {
        m["employee_uuid"]
        for p in b.patrols
        for leg in p["legs"]
        for m in leg["members"]
    }
    return Resolver(
        subjects={m: f"subj-{m[:8]}" for m in members},
        teams={t: f"team-{t[:8]}" for t in b.patrol_team_uuids()},
        patrol_types={p.transport_uuid: p.value for p in build_patrol_types(b)},
        event_types={},
    )


def _plan(b, i):
    return build_patrol(
        b, b.patrols[i], NS, _resolver(b), TZ, tracks_by_day(b.tracks), "test"
    )


def test_patrol_payload_shape():
    b = load_bundle(FIXTURE)
    p = b.patrols[2]  # SMART_000001: team, comment
    plan = _plan(b, 2)
    body = plan.patrol
    assert body["id"] == er_id(NS, "patrol", p["uuid"])
    assert body["title"] == "SMART_000001" and body["priority"] == 0
    assert "state" not in body  # das marks past patrols done
    assert body["notes"] == [{"id": er_id(NS, "note", p["uuid"]), "text": p["comment"]}]
    (seg,) = body["patrol_segments"]
    leg = p["legs"][0]
    assert seg["id"] == er_id(NS, "segment", leg["uuid"])
    assert seg["team"] == f"team-{p['team_uuid'][:8]}"
    leader = next(m for m in leg["members"] if m["leader"])
    assert seg["leader"] == {
        "content_type": "observations.subject",
        "id": f"subj-{leader['employee_uuid'][:8]}",
    }
    assert len(seg["members"]) == len(leg["members"])
    assert seg["time_range"]["start_time"] < seg["time_range"]["end_time"]
    assert "end_time" not in seg


def test_segment_details_carry_fields_and_provenance():
    b = load_bundle(FIXTURE)
    seg = _plan(b, 0).patrol["patrol_segments"][0]
    d = seg["segment_details"]
    assert d["patrol_class"] == "ground" and d["armed"] is False
    assert "mandate" in d
    prov = d["smart_"]
    assert prov["patrol_id"] == "SMART_000002" and prov["leg_id"] == "1"
    assert prov["ca_uuid"] == b.ca_uuid and prov["importer_version"] == "test"
    assert set(prov["time_source"].values()) == {"track"}
    assert "track_times" not in prov


def test_two_legs_two_segments_in_order():
    b = load_bundle(FIXTURE)
    segs = _plan(b, 4).patrol["patrol_segments"]  # SMART_000005
    assert [s["segment_details"]["smart_"]["leg_id"] for s in segs] == [
        "1- Group A",
        "1- Group B",
    ]


def test_leg_without_leader_or_members():
    b = load_bundle(FIXTURE)
    p = dict(b.patrols[0])
    p["legs"] = [dict(p["legs"][0], members=[])]
    seg = build_patrol(b, p, NS, _resolver(b), TZ, {}, "t").patrol["patrol_segments"][0]
    assert "leader" not in seg and seg["members"] == []
    p["legs"] = [
        dict(
            p["legs"][0],
            members=[dict(m, leader=False) for m in b.patrols[0]["legs"][0]["members"]],
        )
    ]
    seg = build_patrol(b, p, NS, _resolver(b), TZ, {}, "t").patrol["patrol_segments"][0]
    assert "leader" not in seg and len(seg["members"]) == 4


def _wps(b):
    return [w for p in b.patrols for leg in p["legs"] for w in leg["waypoints"]]


def _ev_resolver(b, collection="incident_collection"):
    r = _resolver(b)
    r.event_types = {
        h: f"smart-ca-import_{h.strip('.').replace('.', '_')}"
        for h in b.observed_category_hkeys()
    }
    r.collection_type = collection
    return r


def test_event_values_follow_the_choice_rules():
    assert event_value({"type": "LIST", "value": "Fresh Sign"}) == "fresh_sign"
    assert event_value({"type": "TREE", "value": "a.b.c"}) == "a_b_c"
    assert event_value({"type": "MLIST", "value": ["x y", "z"]}) == ["x_y", "z"]
    assert event_value({"type": "NUMERIC", "value": 3.0}) == 3.0
    assert event_value({"type": "BOOLEAN", "value": True}) is True


def test_single_observation_waypoint():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if sum(len(g["observations"]) for g in w["observation_groups"]) == 1
    )
    obs = w["observation_groups"][0]["observations"][0]
    plan = build_waypoint(b, w, "seg", NS, _ev_resolver(b), None)
    assert plan.parent is None
    (ev,) = plan.events
    assert ev["id"] == er_id(NS, "event", obs["uuid"])
    assert ev["patrol_segments"] == ["seg"] and ev["time"] == w["time"]
    assert ev["sort_at"] == w["time"]
    assert ev["location"] == {
        "latitude": w["location"][1],
        "longitude": w["location"][0],
    }
    assert ev["event_details"]["smart_"]["observation_uuid"] == obs["uuid"]
    assert "end_time" not in ev and "collection" not in ev


def test_events_are_reported_by_the_observer_else_the_leg_fallback():
    b = load_bundle(FIXTURE)
    r = _ev_resolver(b)
    p = b.patrols[0]
    leg = p["legs"][0]
    w = next(w for w in leg["waypoints"] if w["observation_groups"])
    leader = next(m["employee_uuid"] for m in leg["members"] if m["leader"])
    assert leg_fallback_subject(leg, r) == r.subjects[leader]
    # the fixture's observations name no observer: the leg's leader reports them
    plan = build_waypoint(b, w, "seg", NS, r, None, leg_fallback_subject(leg, r))
    assert all(
        ev["reported_by"]
        == {"id": r.subjects[leader], "content_type": "observations.subject"}
        for ev in plan.events
    )
    if plan.parent:
        assert plan.parent["reported_by"] == plan.events[0]["reported_by"]
    # an observer with a subject reports their own observation
    other = next(m["employee_uuid"] for m in leg["members"] if not m["leader"])
    w2 = {
        **w,
        "observation_groups": [
            {
                **g,
                "observations": [
                    {**o, "employee_uuid": other} for o in g["observations"]
                ],
            }
            for g in w["observation_groups"]
        ],
    }
    plan2 = build_waypoint(b, w2, "seg", NS, r, None, leg_fallback_subject(leg, r))
    assert all(ev["reported_by"]["id"] == r.subjects[other] for ev in plan2.events)
    # nobody to name: the field is left out
    plan3 = build_waypoint(b, w, "seg", NS, r, None, None)
    assert all("reported_by" not in ev for ev in plan3.events)
    # a leg whose leader has no subject falls back to a member who has one
    r2 = _ev_resolver(b)
    r2.subjects = {k: v for k, v in r2.subjects.items() if k != leader}
    assert (
        leg_fallback_subject(leg, r2)
        == r2.subjects[
            next(
                m["employee_uuid"]
                for m in leg["members"]
                if m["employee_uuid"] in r2.subjects
            )
        ]
    )


def test_multi_observation_waypoint_becomes_a_collection():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if sum(len(g["observations"]) for g in w["observation_groups"]) > 1
    )
    plan = build_waypoint(b, w, "seg", NS, _ev_resolver(b), None)
    assert plan.parent["id"] == er_id(NS, "incident", w["uuid"])
    assert plan.parent["event_type"] == "incident_collection"
    assert all(e["collection"] == {"id": plan.parent["id"]} for e in plan.events)
    ungrouped = build_waypoint(b, w, "seg", NS, _ev_resolver(b, None), None)
    assert ungrouped.parent is None and all(
        "collection" not in e for e in ungrouped.events
    )


def test_waypoint_without_time_or_location():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if w["observation_groups"] and w["observation_groups"][0]["observations"]
    )
    w = dict(w, time=None, location=None)
    plan = build_waypoint(b, w, "seg", NS, _ev_resolver(b), "2012-03-17T08:00:00+01:00")
    assert all(e["time"] == "2012-03-17T08:00:00+01:00" for e in plan.events)
    assert all(e["sort_at"] == "2012-03-17T08:00:00+01:00" for e in plan.events)
    assert all("location" not in e for e in plan.events)


def test_an_event_with_no_time_sends_no_sort_at():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if w["observation_groups"] and w["observation_groups"][0]["observations"]
    )
    plan = build_waypoint(b, dict(w, time=None), "seg", NS, _ev_resolver(b), None)
    assert all("sort_at" not in e for e in plan.events)


def test_a_collection_parent_carries_the_waypoint_time_as_sort_at():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if w.get("time")
        and sum(len(g["observations"]) for g in w["observation_groups"]) > 1
    )
    plan = build_waypoint(b, w, "seg", NS, _ev_resolver(b), None)
    assert plan.parent["sort_at"] == w["time"]


def test_observation_without_event_type_is_reported_not_posted():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if w["observation_groups"] and w["observation_groups"][0]["observations"]
    )
    r = _ev_resolver(b)
    r.event_types = {}
    plan = build_waypoint(b, w, "seg", NS, r, None)
    assert plan.events == [] and len(plan.unmapped) >= 1


def test_waypoint_without_observations_is_skipped():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if not any(g["observations"] for g in w["observation_groups"])
    )
    assert build_waypoint(b, w, "seg", NS, _ev_resolver(b), None) is None


def test_demo_tracks_use_recorded_times():
    b = load_bundle(FIXTURE)
    leg = b.patrols[0]["legs"][0]
    by_day = tracks_by_day(b.tracks)
    batches = build_track_batches(leg, leg_times(leg, by_day, TZ), by_day)
    leader = next(m["employee_uuid"] for m in leg["members"] if m["leader"])
    assert batches and all(
        x.member_uuid == leader and not x.interpolated for x in batches
    )
    first = batches[0].observations[0]
    track = by_day[batches[0].leg_day_uuid][0]
    assert first["recorded_at"] == track["parts"][0]["times"][0]
    lon, lat = track["parts"][0]["coordinates"][0]
    assert first["location"] == {"latitude": lat, "longitude": lon}
    assert first["additional"]["smart_leg_day_uuid"] == batches[0].leg_day_uuid


def test_mismatched_times_are_interpolated_over_the_day():
    day = {
        "uuid": "d1",
        "date": "2020-01-01",
        "start_time": None,
        "end_time": None,
        "rest_minutes": None,
        "start": "2020-01-01T08:00:00+01:00",
        "end": "2020-01-01T10:00:00+01:00",
        "has_track": True,
    }
    leg = {
        "uuid": "L",
        "id": "1",
        "placeholder_dates": False,
        "start_date": "2020-01-01",
        "end_date": "2020-01-01",
        "days": [day],
        "waypoints": [],
        "members": [{"employee_uuid": "m1", "leader": True, "pilot": False}],
    }
    track = {
        "uuid": "t",
        "leg_day_uuid": "d1",
        "parts": [
            {
                "coordinates": [[0, 0], [1, 1], [2, 2]],
                "times": ["2020-01-01T08:00:00+01:00"],
            }
        ],
    }
    by_day = tracks_by_day([track])
    (batch,) = build_track_batches(leg, leg_times(leg, by_day, TZ), by_day)
    assert batch.interpolated
    times = [o["recorded_at"] for o in batch.observations]
    assert times == [
        "2020-01-01T08:00:00+01:00",
        "2020-01-01T09:00:00+01:00",
        "2020-01-01T10:00:00+01:00",
    ]


def test_track_member_falls_back_and_can_be_absent():
    m = lambda u, lead: {"employee_uuid": u, "leader": lead, "pilot": False}  # noqa: E731
    assert track_member({"members": [m("a", False), m("b", True)]}) == "b"
    assert track_member({"members": [m("a", False), m("b", False)]}) == "a"
    assert track_member({"members": []}) is None


def test_untimed_tracks_on_one_day_get_distinct_times():
    day = {
        "uuid": "d1",
        "date": "2020-01-01",
        "start_time": None,
        "end_time": None,
        "rest_minutes": None,
        "start": "2020-01-01T08:00:00+01:00",
        "end": "2020-01-01T10:00:00+01:00",
        "has_track": True,
    }
    leg = {
        "uuid": "L",
        "id": "1",
        "placeholder_dates": False,
        "start_date": "2020-01-01",
        "end_date": "2020-01-01",
        "days": [day],
        "waypoints": [],
        "members": [{"employee_uuid": "m1", "leader": True, "pilot": False}],
    }
    tracks = [
        {
            "uuid": f"t{i}",
            "leg_day_uuid": "d1",
            "parts": [{"coordinates": [[i, 0], [i, 1], [i, 2]]}],
        }
        for i in range(2)
    ]
    by_day = tracks_by_day(tracks)
    batches = build_track_batches(leg, leg_times(leg, by_day, TZ), by_day)
    times = [o["recorded_at"] for b in batches for o in b.observations]
    assert len(times) == 6 and len(set(times)) == 6
    assert all(b.interpolated for b in batches)


def _one_day_leg(tracks):
    day = {
        "uuid": "d1",
        "date": "2020-01-01",
        "start_time": None,
        "end_time": None,
        "rest_minutes": None,
        "start": "2020-01-01T08:00:00+01:00",
        "end": "2020-01-01T10:00:00+01:00",
        "has_track": True,
    }
    leg = {
        "uuid": "L",
        "id": "1",
        "placeholder_dates": False,
        "start_date": "2020-01-01",
        "end_date": "2020-01-01",
        "days": [day],
        "waypoints": [],
        "members": [],  # a leg's place does not depend on whose track it is
    }
    by_day = tracks_by_day([{"leg_day_uuid": "d1", **t} for t in tracks])
    return leg_times(leg, by_day, TZ), by_day


def test_leg_locations_are_the_earliest_and_latest_track_points():
    # the later track is listed first: the order is by time, not by position
    lt, by_day = _one_day_leg(
        [
            {
                "uuid": "late",
                "parts": [
                    {
                        "coordinates": [[11.5, -0.5], [11.6, -0.6]],
                        "times": [
                            "2020-01-01T09:00:00+01:00",
                            "2020-01-01T09:30:00+01:00",
                        ],
                    }
                ],
            },
            {
                "uuid": "early",
                "parts": [
                    {
                        "coordinates": [[11.1, -0.1], [11.2, -0.2]],
                        "times": [
                            "2020-01-01T08:05:00+01:00",
                            "2020-01-01T08:20:00+01:00",
                        ],
                    }
                ],
            },
        ]
    )
    assert leg_locations(lt, by_day) == (
        {"latitude": -0.1, "longitude": 11.1},
        {"latitude": -0.6, "longitude": 11.6},
    )


def test_leg_locations_of_an_untimed_track_follow_its_points():
    lt, by_day = _one_day_leg(
        [
            {
                "uuid": "t",
                "parts": [{"coordinates": [[11.1, -0.1], [11.2, -0.2], [11.3, -0.3]]}],
            }
        ]
    )
    assert leg_locations(lt, by_day) == (
        {"latitude": -0.1, "longitude": 11.1},
        {"latitude": -0.3, "longitude": 11.3},
    )


def test_leg_locations_skip_points_off_the_earth_and_legs_without_a_track():
    lt, by_day = _one_day_leg(
        [{"uuid": "t", "parts": [{"coordinates": [[999, 0], [11.2, -0.2], [0, -95]]}]}]
    )
    only = {"latitude": -0.2, "longitude": 11.2}
    assert leg_locations(lt, by_day) == (only, only)
    lt, by_day = _one_day_leg([])
    assert leg_locations(lt, by_day) == (None, None)
    lt, by_day = _one_day_leg([{"uuid": "t", "parts": [{"coordinates": []}]}])
    assert leg_locations(lt, by_day) == (None, None)


def test_patrol_legs_carry_the_ends_of_their_track():
    b = load_bundle(FIXTURE)
    for patrol in b.patrols:
        by_day = tracks_by_day(b.tracks.for_patrol(patrol["uuid"]))
        plan = build_patrol(b, patrol, NS, _resolver(b), TZ, by_day, "t")
        for leg, seg in zip(
            patrol["legs"], plan.patrol["patrol_segments"], strict=True
        ):
            start, end = leg_locations(plan.leg_times[leg["uuid"]], by_day)
            assert seg.get("start_location") == start and seg.get("end_location") == end
    # the demo's first leg: three days of track, its first point and its last
    patrol = b.patrols[0]
    by_day = tracks_by_day(b.tracks.for_patrol(patrol["uuid"]))
    seg = build_patrol(b, patrol, NS, _resolver(b), TZ, by_day, "t").patrol[
        "patrol_segments"
    ][0]
    assert seg["start_location"] == {"latitude": -0.1806, "longitude": 11.2626}
    assert seg["end_location"] == {"latitude": -0.2283, "longitude": 11.2774}


# ── POLYGON attributes ────────────────────────────────────────────

SQUARE = [[11.0, -0.2], [11.001, -0.2], [11.001, -0.199], [11.0, -0.199], [11.0, -0.2]]
SQUARE_2 = [
    [11.01, -0.2],
    [11.011, -0.2],
    [11.011, -0.199],
    [11.01, -0.199],
    [11.01, -0.2],
]
HOLE = [[11.0002, -0.1998], [11.0004, -0.1998], [11.0004, -0.1996], [11.0002, -0.1998]]


def _single(b):
    """A located waypoint with one observation."""
    return next(
        w
        for w in _wps(b)
        if w.get("location")
        and sum(len(g["observations"]) for g in w["observation_groups"]) == 1
    )


def _with_polygon(w, value, **extra):
    """The waypoint, its observations given a POLYGON attribute."""
    attr = {"key": "boundary", "type": "POLYGON", "value": value, **extra}
    return {
        **w,
        "observation_groups": [
            {
                **g,
                "observations": [
                    {**o, "attributes": [*o["attributes"], attr]}
                    for o in g["observations"]
                ],
            }
            for g in w["observation_groups"]
        ],
    }


def _polygon_resolver(b, w):
    """The resolver of a site where the waypoint's event types are polygons."""
    r = _ev_resolver(b)
    r.polygon_types = {
        r.event_types[o["category_hkey"]]
        for g in w["observation_groups"]
        for o in g["observations"]
    }
    return r


def _metres(a, b_):
    """Distance between two [lon, lat] a few metres apart."""
    import math

    dx = (a[0] - b_[0]) * 111_320.0 * math.cos(math.radians((a[1] + b_[1]) / 2))
    dy = (a[1] - b_[1]) * 111_320.0
    return math.hypot(dx, dy)


def test_a_polygon_value_is_never_an_event_detail():
    geometry = {"type": "Polygon", "coordinates": [SQUARE]}
    assert event_value({"type": "POLYGON", "value": geometry}) is None
    assert event_value({"type": "POLYGON", "value": None}) is None


def test_a_polygon_event_sends_its_polygon_as_the_geometry():
    b = load_bundle(FIXTURE)
    w = _single(b)
    wp = _with_polygon(
        w,
        {"type": "Polygon", "coordinates": [SQUARE, HOLE]},
        area=12345.6,
        perimeter=444.4,
    )
    (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
    assert "location" not in ev  # das refuses it on a polygon event type
    assert ev["geometry"] == {
        "type": "Feature",
        # das keeps the exterior ring only
        "geometry": {"type": "Polygon", "coordinates": [SQUARE]},
        "properties": {
            "smart_synthetic": False,
            "smart_area": 12345.6,
            "smart_perimeter": 444.4,
        },
    }
    assert "boundary" not in ev["event_details"]
    smart = ev["event_details"]["smart_"]
    assert smart["synthetic_geometry"] is False
    assert "synthetic_geometry_reason" not in smart
    assert smart["waypoint_location"] == {
        "longitude": w["location"][0],
        "latitude": w["location"][1],
    }


def test_a_polygon_without_smart_figures_carries_only_the_marker():
    b = load_bundle(FIXTURE)
    w = _single(b)
    wp = _with_polygon(w, {"type": "Polygon", "coordinates": [SQUARE]})
    (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
    assert ev["geometry"]["properties"] == {"smart_synthetic": False}


def test_a_multipolygon_is_a_feature_per_polygon():
    b = load_bundle(FIXTURE)
    w = _single(b)
    value = {"type": "MultiPolygon", "coordinates": [[SQUARE, HOLE], [SQUARE_2]]}
    wp = _with_polygon(w, value, area=2.0)
    (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
    assert ev["geometry"]["type"] == "FeatureCollection"
    assert [f["geometry"] for f in ev["geometry"]["features"]] == [
        {"type": "Polygon", "coordinates": [SQUARE]},
        {"type": "Polygon", "coordinates": [SQUARE_2]},
    ]
    assert all(f["type"] == "Feature" for f in ev["geometry"]["features"])
    # SMART's figures are of the whole shape: each part says how many there are
    assert all(
        f["properties"]
        == {"smart_synthetic": False, "smart_area": 2.0, "smart_parts": 2}
        for f in ev["geometry"]["features"]
    )
    # a multipolygon of one polygon is a plain feature
    wp1 = _with_polygon(w, {"type": "MultiPolygon", "coordinates": [[SQUARE]]})
    (ev1,) = build_waypoint(b, wp1, "seg", NS, _polygon_resolver(b, w), None).events
    assert ev1["geometry"]["type"] == "Feature"
    assert ev1["geometry"]["properties"] == {"smart_synthetic": False}


def test_a_point_only_observation_of_a_polygon_type_gets_a_small_triangle():
    b = load_bundle(FIXTURE)
    w = _single(b)
    lon, lat = w["location"]
    for wp in (w, _with_polygon(w, None)):
        (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
        assert "location" not in ev
        feature = ev["geometry"]
        assert feature["type"] == "Feature"
        assert feature["properties"] == {"smart_synthetic": True}
        assert feature["geometry"]["type"] == "Polygon"
        (ring,) = feature["geometry"]["coordinates"]
        assert len(ring) == 4 and ring[0] == ring[-1]
        corners = ring[:3]
        # 10 m from the waypoint to each corner, the waypoint at the centre
        assert all(abs(_metres(c, [lon, lat]) - 10.0) < 0.1 for c in corners)
        sides = [_metres(corners[i], corners[(i + 1) % 3]) for i in range(3)]
        assert max(sides) - min(sides) < 0.1 and abs(sides[0] - 17.32) < 0.1
        assert abs(sum(c[0] for c in corners) / 3 - lon) < 1e-6
        assert abs(sum(c[1] for c in corners) / 3 - lat) < 1e-6
        smart = ev["event_details"]["smart_"]
        assert smart["synthetic_geometry"] is True
        assert smart["synthetic_geometry_reason"] == "no_polygon"
        assert smart["waypoint_location"] == {"longitude": lon, "latitude": lat}


def test_the_triangle_keeps_its_size_far_from_the_equator():
    from er_smart_sync.smart_to_er_patrols import synthetic_triangle

    ring = synthetic_triangle(20.0, 65.0)
    assert all(abs(_metres(c, [20.0, 65.0]) - 10.0) < 0.1 for c in ring[:3])


def test_a_polygon_event_with_no_position_and_no_polygon_sends_neither():
    b = load_bundle(FIXTURE)
    w = _single(b)
    (ev,) = build_waypoint(
        b, dict(w, location=None), "seg", NS, _polygon_resolver(b, w), None
    ).events
    assert "location" not in ev and "geometry" not in ev
    smart = ev["event_details"]["smart_"]
    assert smart["synthetic_geometry"] is False and "waypoint_location" not in smart


def test_a_polygon_that_cannot_be_drawn_falls_back_to_the_triangle():
    b = load_bundle(FIXTURE)
    w = _single(b)
    for bad in (
        {"type": "Polygon", "coordinates": []},
        {"type": "Polygon", "coordinates": [SQUARE[:2]]},
        {"type": "LineString", "coordinates": SQUARE},
        "POLYGON ((0 0, 1 0, 1 1, 0 0))",
    ):
        (ev,) = build_waypoint(
            b, _with_polygon(w, bad), "seg", NS, _polygon_resolver(b, w), None
        ).events
        assert ev["geometry"]["properties"] == {"smart_synthetic": True}
        assert "boundary" not in ev["event_details"]
        smart = ev["event_details"]["smart_"]
        assert smart["synthetic_geometry_reason"] == "not_a_polygon"


def test_a_point_event_type_keeps_the_location_and_counts_the_polygon_left_out():
    b = load_bundle(FIXTURE)
    w = _single(b)
    obs = w["observation_groups"][0]["observations"][0]
    wp = _with_polygon(w, {"type": "Polygon", "coordinates": [SQUARE]})
    plan = build_waypoint(b, wp, "seg", NS, _ev_resolver(b), None)
    (ev,) = plan.events
    assert ev["location"] == {
        "latitude": w["location"][1],
        "longitude": w["location"][0],
    }
    assert "geometry" not in ev and "boundary" not in ev["event_details"]
    assert "synthetic_geometry" not in ev["event_details"]["smart_"]
    assert "waypoint_location" not in ev["event_details"]["smart_"]
    assert plan.polygons_dropped == [obs["uuid"]]
    # no polygon recorded: nothing was left out
    assert build_waypoint(b, w, "seg", NS, _ev_resolver(b), None).polygons_dropped == []
    assert (
        build_waypoint(
            b, _with_polygon(w, None), "seg", NS, _ev_resolver(b), None
        ).polygons_dropped
        == []
    )


def test_the_collection_of_polygon_events_keeps_the_waypoint_location():
    b = load_bundle(FIXTURE)
    w = next(
        w
        for w in _wps(b)
        if w.get("location")
        and sum(len(g["observations"]) for g in w["observation_groups"]) > 1
    )
    plan = build_waypoint(b, w, "seg", NS, _polygon_resolver(b, w), None)
    assert plan.parent["location"] == {
        "latitude": w["location"][1],
        "longitude": w["location"][0],
    }
    assert "geometry" not in plan.parent
    assert "waypoint_location" not in plan.parent["event_details"]["smart_"]
    assert all("location" not in e and "geometry" in e for e in plan.events)


def _multi(ring):
    """A value as SMART exports it: a multipolygon of one polygon, one ring."""
    return {"type": "MultiPolygon", "coordinates": [[ring]]}


def test_a_smart_multipolygon_of_one_ring_is_one_feature_with_its_figures():
    b = load_bundle(FIXTURE)
    w = _single(b)
    wp = _with_polygon(w, _multi(SQUARE), area=0.0123, perimeter=0.444)
    (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
    assert ev["geometry"] == {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [SQUARE]},
        "properties": {
            "smart_synthetic": False,
            "smart_area": 0.0123,
            "smart_perimeter": 0.444,
        },
    }


def test_a_ring_with_too_few_distinct_points_is_not_a_polygon():
    b = load_bundle(FIXTURE)
    w = _single(b)
    a, c, d = [11.0, -0.2], [11.001, -0.2], [11.001, -0.199]
    for ring in (
        [a, c, a],  # three points, two distinct
        [a, c, c, a],  # four points, two distinct
        [a, a, a, a],
        [a, c],
        [a],
    ):
        wp = _with_polygon(w, _multi(ring), area=1.0, perimeter=2.0)
        plan = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None)
        (ev,) = plan.events
        assert ev["geometry"]["properties"] == {"smart_synthetic": True}, ring
        assert len(ev["geometry"]["geometry"]["coordinates"][0]) == 4
        smart = ev["event_details"]["smart_"]
        assert smart["synthetic_geometry"] is True
        assert smart["synthetic_geometry_reason"] == "not_a_polygon"
        # on a point type there is no polygon to leave out
        point = build_waypoint(b, wp, "seg", NS, _ev_resolver(b), None)
        assert point.polygons_dropped == [] and "location" in point.events[0]
    # four points, three distinct: a closed triangle, a polygon
    wp = _with_polygon(w, _multi([a, c, d, a]))
    (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
    assert ev["geometry"]["properties"] == {"smart_synthetic": False}
    assert ev["geometry"]["geometry"]["coordinates"] == [[a, c, d, a]]


def test_a_ring_that_is_not_closed_is_closed():
    b = load_bundle(FIXTURE)
    w = _single(b)
    for value in (
        _multi(SQUARE[:-1]),
        {"type": "Polygon", "coordinates": [SQUARE[:-1]]},
    ):
        wp = _with_polygon(w, value)
        (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
        assert ev["geometry"]["properties"] == {"smart_synthetic": False}
        assert ev["geometry"]["geometry"]["coordinates"] == [SQUARE]
    # three distinct points left open are a triangle once closed
    a, c, d = [11.0, -0.2], [11.001, -0.2], [11.001, -0.199]
    wp = _with_polygon(w, _multi([a, c, d]))
    (ev,) = build_waypoint(b, wp, "seg", NS, _polygon_resolver(b, w), None).events
    assert ev["geometry"]["geometry"]["coordinates"] == [[a, c, d, a]]
    # the bundle's own value is not changed
    assert wp["observation_groups"][0]["observations"][0]["attributes"][-1][
        "value"
    ] == _multi([a, c, d])


def test_a_multipolygon_keeps_its_polygons_that_can_be_drawn():
    b = load_bundle(FIXTURE)
    w = _single(b)
    line = [[11.0, -0.2], [11.001, -0.2], [11.0, -0.2]]
    value = {"type": "MultiPolygon", "coordinates": [[line], [SQUARE, HOLE]]}
    (ev,) = build_waypoint(
        b, _with_polygon(w, value), "seg", NS, _polygon_resolver(b, w), None
    ).events
    assert ev["geometry"]["type"] == "Feature"
    assert ev["geometry"]["geometry"]["coordinates"] == [SQUARE]
    assert ev["geometry"]["properties"] == {"smart_synthetic": False}


# ── an event type chosen among a category's variants ──────────────


def test_an_event_of_a_type_chosen_among_variants_says_so():
    b = load_bundle(FIXTURE)
    resolver = _ev_resolver(b)
    hkeys = sorted(resolver.event_types)
    resolver.event_types = {h: f"type_{i}" for i, h in enumerate(hkeys)}
    resolver.event_type_variants = {hkeys[0]: ["type_0", "type_other"]}
    plans = [build_waypoint(b, w, "seg", NS, resolver, None) for w in _wps(b)]
    events = [e for plan in plans if plan for e in plan.events]
    marked = [
        e for e in events if "event_type_chosen_from" in e["event_details"]["smart_"]
    ]
    assert marked and {e["event_type"] for e in marked} == {"type_0"}
    assert all(
        e["event_details"]["smart_"]["event_type_chosen_from"]
        == ["type_0", "type_other"]
        for e in marked
    )
    assert all(e in marked for e in events if e["event_type"] == "type_0")


# ── several event type sets: each observation takes its route ────────────


def _routed_waypoint(b):
    from er_smart_sync.event_type_routes import Route

    w = next(
        w
        for w in _wps(b)
        if len(
            {
                o["category_hkey"]
                for g in w["observation_groups"]
                for o in g["observations"]
            }
        )
        > 1
    )
    w = {**w, "configurable_model_uuid": "AA-11"}
    first, second = sorted(
        {o["category_hkey"] for g in w["observation_groups"] for o in g["observations"]}
    )[:2]
    r = _ev_resolver(b)
    r.event_types = {}
    r.event_type_routes = {
        ("aa11", first): Route("herders_first", 1, "waypoint_model"),
        ("aa11", second): Route("base_second", 0, "base"),
    }
    r.event_type_variants = {"herders_first": ["herders_first", "herders_other"]}
    return w, first, second, r


def test_each_observation_takes_its_own_route():
    b = load_bundle(FIXTURE)
    w, first, second, r = _routed_waypoint(b)
    plan = build_waypoint(b, w, "seg", NS, r, None)
    cats = {
        o["uuid"]: o["category_hkey"]
        for g in w["observation_groups"]
        for o in g["observations"]
    }
    seen = set()
    for ev in plan.events:
        smart = ev["event_details"]["smart_"]
        h = cats[smart["observation_uuid"]]
        seen.add(h)
        assert smart["configurable_model_uuid"] == "aa11"
        if h == first:
            assert ev["event_type"] == "herders_first"
            assert smart["event_type_route"] == "waypoint_model"
            assert smart["event_type_chosen_from"] == ["herders_first", "herders_other"]
        else:
            assert h == second and ev["event_type"] == "base_second"
            assert smart["event_type_route"] == "base"
            assert "event_type_chosen_from" not in smart
    assert seen == {first, second}
    assert sorted(plan.routes) == sorted(
        "waypoint_model"
        if cats[e["event_details"]["smart_"]["observation_uuid"]] == first
        else "base"
        for e in plan.events
    )
    # the collection is the waypoint's, whatever its observations' sets
    plain = build_waypoint(
        b, {**w, "configurable_model_uuid": None}, "seg", NS, _ev_resolver(b), None
    )
    assert (
        plan.parent["event_type"] == plain.parent["event_type"] == "incident_collection"
    )
    assert plan.parent["id"] == plain.parent["id"]


def test_an_observation_without_a_route_is_left_out():
    b = load_bundle(FIXTURE)
    w, first, second, r = _routed_waypoint(b)
    del r.event_type_routes[("aa11", second)]
    plan = build_waypoint(b, w, "seg", NS, r, None)
    cats = {
        o["uuid"]: o["category_hkey"]
        for g in w["observation_groups"]
        for o in g["observations"]
    }
    assert plan.events and {e["event_type"] for e in plan.events} == {"herders_first"}
    assert sorted(plan.unmapped) == sorted(u for u, h in cats.items() if h != first)


def test_without_routes_the_details_are_as_before():
    b = load_bundle(FIXTURE)
    w, *_ = _routed_waypoint(b)
    plan = build_waypoint(b, w, "seg", NS, _ev_resolver(b), None)
    assert plan.routes == []
    for ev in plan.events:
        assert "event_type_route" not in ev["event_details"]["smart_"]
        assert ev["event_details"]["smart_"]["configurable_model_uuid"] == "aa11"
    unmarked = build_waypoint(
        b,
        {k: v for k, v in w.items() if k != "configurable_model_uuid"},
        "seg",
        NS,
        _ev_resolver(b),
        None,
    )
    assert all(
        "configurable_model_uuid" not in e["event_details"]["smart_"]
        for e in unmarked.events
    )


def test_a_left_out_observation_builds_no_event_and_is_not_unmapped():
    from er_smart_sync.event_type_routes import Route

    b = load_bundle(FIXTURE)
    w, first, second, r = _routed_waypoint(b)
    r.event_type_routes[("aa11", second)] = Route(None, 0, "left_out")
    cats = {
        o["uuid"]: o["category_hkey"]
        for g in w["observation_groups"]
        for o in g["observations"]
    }
    plan = build_waypoint(b, w, "seg", NS, r, None)
    assert plan.unmapped == []
    assert sorted(plan.left_out) == sorted(u for u, h in cats.items() if h == second)
    assert {e["event_type"] for e in plan.events} == {"herders_first"}
    kept = [u for u, h in cats.items() if h == first]
    # a collection is for the observations that are loaded
    assert (plan.parent is not None) == (len(kept) > 1)
    r.event_type_routes[("aa11", first)] = Route(None, -1, "left_out")
    gone = build_waypoint(b, w, "seg", NS, r, None)
    assert gone.events == [] and gone.parent is None and len(gone.left_out) == len(cats)


def test_a_segment_whose_times_were_adjusted_says_so():
    b = load_bundle(FIXTURE)
    p = b.patrols[0]
    leg = p["legs"][0]
    leg["days"] = leg["days"][:1]
    for d in leg["days"]:
        d["start"] = d["end"] = f"{d['date']}T10:00:00+01:00"
    leg["waypoints"] = []
    plan = build_patrol(b, p, NS, _resolver(b), TZ, {}, "test")
    seg = plan.patrol["patrol_segments"][0]
    assert seg["time_range"]["start_time"] < seg["time_range"]["end_time"]
    assert seg["segment_details"]["smart_"]["time_range"] == "no_duration"
    other = build_patrol(b, b.patrols[1], NS, _resolver(b), TZ, {}, "test")
    assert "time_range" not in other.patrol["patrol_segments"][0]["segment_details"]["smart_"]


def test_an_untimed_track_on_a_day_of_one_instant_keeps_every_point():
    day = {
        "uuid": "d1",
        "date": "2020-01-01",
        "start_time": None,
        "end_time": None,
        "rest_minutes": None,
        "start": "2020-01-01T08:00:00+01:00",
        "end": "2020-01-01T08:00:00+01:00",
        "has_track": True,
    }
    leg = {
        "uuid": "L",
        "id": "1",
        "placeholder_dates": False,
        "start_date": "2020-01-01",
        "end_date": "2020-01-01",
        "days": [day],
        "waypoints": [],
        "members": [{"employee_uuid": "m1", "leader": True, "pilot": False}],
    }
    track = {
        "uuid": "t",
        "leg_day_uuid": "d1",
        "parts": [{"coordinates": [[0, 0], [1, 1], [2, 2], [3, 3]]}],
    }
    by_day = tracks_by_day([track])
    (batch,) = build_track_batches(leg, leg_times(leg, by_day, TZ), by_day)
    times = [o["recorded_at"] for o in batch.observations]
    assert len(set(times)) == 4
    assert times[0] == "2020-01-01T08:00:00+01:00"
    assert times[-1] == "2020-01-01T08:00:03+01:00"
