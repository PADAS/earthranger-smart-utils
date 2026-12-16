"""Pure transform from one bundle patrol to the EarthRanger payloads that
import-patrols writes: the patrol with its segments and note, the events per
waypoint, and the track observations per leg day. No I/O; ids come from
patrol_ids, times from patrol_times, values from the same rules the data
model syncs used."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from .bundle import Bundle
from .choices import sanitize_choice_value, shorten_choice_value
from .event_type_routes import norm_model
from .patrol_ids import er_id
from .patrol_times import DayTimes, LegTimes, fully_timed, leg_times, parse_ts
from .smart_to_er_patrol_schema import CUSTOM_FIELD_PREFIX, choice_value


@dataclass
class Resolver:
    subjects: dict
    teams: dict
    patrol_types: dict
    event_types: dict
    collection_type: str | None = None
    # the event type values that are polygons on the site (geometry_type
    # "Polygon"): their events take a geometry, and das refuses a location
    polygon_types: set = field(default_factory=set)
    # category hkey -> the event types that are its variants on the site (one
    # per form of a configurable model), for the categories whose event type
    # was chosen among them (preflight.widest_variant)
    event_type_variants: dict = field(default_factory=dict)
    # With several sets of event types on the site (preflight's
    # event_type_sets): (waypoint's configurable model or None, category hkey)
    # -> its event_type_routes.Route. When set it replaces event_types, and
    # event_type_variants is keyed by event type.
    event_type_routes: dict = field(default_factory=dict)


@dataclass
class PatrolPlan:
    patrol: dict
    segment_ids: dict = field(default_factory=dict)
    leg_times: dict = field(default_factory=dict)


def _attr_value(attr, value):
    """A custom patrol attribute's value as the segment schema stores it."""
    t = (attr.type or "").strip()
    if t in ("LIST", "TREE", "MLIST"):

        def one(v):
            opt = next((o for o in attr.options if o.key == v), None)
            return choice_value(opt) if opt else sanitize_choice_value(str(v))

        if isinstance(value, list):
            return [one(v) for v in value]
        return one(value)
    return value


def segment_details(
    bundle: Bundle, patrol: dict, leg: dict, lt: LegTimes, importer_version: str
) -> dict:
    ref = bundle.reference
    by_uuid = {x.uuid: x for x in ref.mandates + ref.stations if x.uuid}
    d: dict = {}
    if patrol.get("objective"):
        d["objective"] = patrol["objective"]
    if leg.get("mandate_uuid") in by_uuid:
        d["mandate"] = choice_value(by_uuid[leg["mandate_uuid"]])
    if patrol.get("station_uuid") in by_uuid:
        d["station"] = choice_value(by_uuid[patrol["station_uuid"]])
    if patrol.get("patrol_type"):
        d["patrol_class"] = patrol["patrol_type"].lower()
    if patrol.get("armed") is not None:
        d["armed"] = bool(patrol["armed"])
    if patrol.get("comment"):
        d["comment"] = patrol["comment"]
    attrs = {a.uuid: a for a in ref.patrol_attributes}
    for a in patrol.get("attributes") or []:
        attr = attrs.get(a.get("attribute_uuid"))
        if attr is not None and a.get("value") is not None:
            key = f"{CUSTOM_FIELD_PREFIX}{sanitize_choice_value(attr.key)}"
            d[key] = _attr_value(attr, a["value"])
    prov = {
        "patrol_uuid": patrol["uuid"],
        "patrol_id": patrol.get("id"),
        "leg_uuid": leg["uuid"],
        "leg_id": leg.get("id"),
        "ca_uuid": bundle.ca_uuid,
        "time_source": lt.sources,
        "bundle_generated_at": bundle.manifest.generated_at,
        "importer_version": importer_version,
    }
    if any(day.track_times == "interpolated" for day in lt.days):
        prov["track_times"] = "interpolated"
    if lt.adjusted:
        prov["time_range"] = lt.adjusted
    d["smart_"] = prov
    return d


def build_patrol(
    bundle: Bundle,
    patrol: dict,
    ns,
    resolver: Resolver,
    tz: ZoneInfo,
    by_day: dict,
    importer_version: str,
) -> PatrolPlan:
    plan = PatrolPlan(patrol={})
    segments = []
    for leg in patrol["legs"]:
        lt = leg_times(leg, by_day, tz)
        seg_id = er_id(ns, "segment", leg["uuid"])
        plan.segment_ids[leg["uuid"]] = seg_id
        plan.leg_times[leg["uuid"]] = lt
        seg: dict = {"id": seg_id}
        ptype = resolver.patrol_types.get(leg.get("transport_uuid"))
        if ptype:
            seg["patrol_type"] = ptype
        if lt.start is not None:
            seg["time_range"] = {
                "start_time": lt.start.isoformat(),
                "end_time": lt.end.isoformat(),
            }
        leader = next((m for m in leg["members"] if m["leader"]), None)
        if leader and leader["employee_uuid"] in resolver.subjects:
            seg["leader"] = {
                "content_type": "observations.subject",
                "id": resolver.subjects[leader["employee_uuid"]],
            }
        seg["members"] = [
            resolver.subjects[m["employee_uuid"]]
            for m in leg["members"]
            if m["employee_uuid"] in resolver.subjects
        ]
        if patrol.get("team_uuid") in resolver.teams:
            seg["team"] = resolver.teams[patrol["team_uuid"]]
        start_location, end_location = leg_locations(lt, by_day)
        if start_location:
            seg["start_location"] = start_location
            seg["end_location"] = end_location
        seg["segment_details"] = segment_details(
            bundle, patrol, leg, lt, importer_version
        )
        segments.append(seg)
    body = {
        "id": er_id(ns, "patrol", patrol["uuid"]),
        "title": patrol.get("id") or patrol["uuid"],
        "priority": 0,
        "patrol_segments": segments,
    }
    if patrol.get("objective"):
        body["objective"] = patrol["objective"]
    if patrol.get("comment"):
        body["notes"] = [
            {"id": er_id(ns, "note", patrol["uuid"]), "text": patrol["comment"]}
        ]
    plan.patrol = body
    return plan


POLYGON = "POLYGON"
# an event type's geometry_type on the site when its events are polygons
POLYGON_GEOMETRY = "Polygon"
# A point-only observation of a polygon event type gets a triangle this far
# from the waypoint to each corner.
TRIANGLE_RADIUS_M = 10.0
_METRES_PER_DEGREE = 111_320.0


def synthetic_triangle(
    lon: float, lat: float, radius_m: float = TRIANGLE_RADIUS_M
) -> list:
    """A closed ring of [lon, lat]: an equilateral triangle centred on the
    point, radius_m from the centre to each corner, one corner due north."""
    d_lat = radius_m / _METRES_PER_DEGREE
    # a degree of longitude shrinks with the latitude's cosine
    d_lon = d_lat / max(math.cos(math.radians(lat)), 1e-6)
    ring = []
    for bearing in (0.0, 240.0, 120.0):  # counter-clockwise, as GeoJSON asks
        b = math.radians(bearing)
        ring.append(
            [round(lon + d_lon * math.sin(b), 7), round(lat + d_lat * math.cos(b), 7)]
        )
    return [*ring, list(ring[0])]


def _ring(ring) -> list | None:
    """The ring as das can draw it, or None when it is not a polygon. A ring
    whose last position is not its first is closed. A polygon needs three
    distinct positions, so four with the closing one: SMART exports hold
    shapes with fewer (a line there and back, a single point)."""
    if not isinstance(ring, list):
        return None
    for c in ring:
        if not isinstance(c, (list, tuple)) or len(c) < 2:
            return None
        if not (_number(c[0]) and _number(c[1])):
            return None
    if not ring:
        return None
    if list(ring[0][:2]) != list(ring[-1][:2]):
        ring = [*ring, list(ring[0])]
    if len(ring) < 4 or len({(c[0], c[1]) for c in ring}) < 3:
        return None
    return ring


def polygon_rings(value) -> list:
    """The exterior ring of each polygon in a POLYGON attribute's value (a
    GeoJSON Polygon or MultiPolygon). das stores an exterior ring only, so
    holes are left out. Empty for a value that holds no ring to draw."""
    if not isinstance(value, dict):
        return []
    coordinates = value.get("coordinates")
    if not isinstance(coordinates, list):
        return []
    if value.get("type") == "Polygon":
        polygons = [coordinates]
    elif value.get("type") == "MultiPolygon":
        polygons = coordinates
    else:
        return []
    rings = [_ring(p[0]) for p in polygons if isinstance(p, list) and p]
    return [r for r in rings if r]


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _feature(ring: list, properties: dict) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "properties": dict(properties),
    }


# why an event of a polygon type carries a drawn triangle, not SMART's shape
NO_POLYGON = "no_polygon"  # SMART recorded a point only
NOT_A_POLYGON = "not_a_polygon"  # SMART's shape has too few distinct points


def has_polygon(o: dict) -> bool:
    """Whether the observation recorded a polygon that can be drawn."""
    return any(
        (a.get("type") or "").strip() == POLYGON and polygon_rings(a.get("value"))
        for a in o.get("attributes") or []
    )


def synthetic_reason(o: dict) -> str | None:
    """Why the observation's event of a polygon type would carry a drawn
    triangle: NO_POLYGON, NOT_A_POLYGON, or None when SMART's polygon can be
    drawn."""
    if has_polygon(o):
        return None
    shaped = any(
        (a.get("type") or "").strip() == POLYGON and a.get("value") is not None
        for a in o.get("attributes") or []
    )
    return NOT_A_POLYGON if shaped else NO_POLYGON


def event_geometry(o: dict, location) -> tuple:
    """(geometry, reason) for an observation's event of a polygon event
    type. The geometry is what das takes for an event's `geometry`: a GeoJSON
    Feature, or a FeatureCollection of one Feature per polygon. Its
    properties say whether SMART recorded the shape (`smart_synthetic` false,
    with SMART's own area and perimeter when it gave them) or this import drew
    it around the waypoint (`smart_synthetic` true). The reason is None for
    SMART's own shape, else why there is none to draw (see synthetic_reason).
    The geometry is None when there is neither a polygon nor a position."""
    features = []
    for a in o.get("attributes") or []:
        if (a.get("type") or "").strip() != POLYGON:
            continue
        rings = polygon_rings(a.get("value"))
        properties: dict = {"smart_synthetic": False}
        for key in ("area", "perimeter"):
            if _number(a.get(key)):
                properties[f"smart_{key}"] = a[key]
        if len(rings) > 1:
            # SMART's figures are of the whole shape, not of this part
            properties["smart_parts"] = len(rings)
        features += [_feature(r, properties) for r in rings]
    if len(features) == 1:
        return features[0], None
    if features:
        return {"type": "FeatureCollection", "features": features}, None
    reason = synthetic_reason(o)
    if location:
        lon, lat = location
        return _feature(synthetic_triangle(lon, lat), {"smart_synthetic": True}), reason
    return None, reason


def _choice_key(v) -> str:
    return shorten_choice_value(sanitize_choice_value(str(v)))


def event_value(a: dict):
    """An observation attribute value as the event type built by the data
    model sync stores it (option values are sanitized, shortened keys)."""
    t, v = (a.get("type") or "").strip(), a.get("value")
    if v is None or t == POLYGON:
        # a polygon is the event's geometry (see event_geometry), not a detail
        return None
    if t in ("LIST", "TREE"):
        return _choice_key(v)
    if t == "MLIST":
        return [_choice_key(x) for x in (v if isinstance(v, list) else [v])]
    return v


@dataclass
class WaypointPlan:
    waypoint_uuid: str
    parent: dict | None
    events: list
    attachments: list
    unmapped: list
    # event id -> the files of that event's own observation
    observation_attachments: dict = field(default_factory=dict)
    # observations whose polygon was left out: their event type is a point
    # type on the site, so the event carries the waypoint's location only
    polygons_dropped: list = field(default_factory=list)
    # with event type routes: the rule that chose each event's type, in order
    routes: list = field(default_factory=list)
    # observations chosen not to be loaded (a LEFT_OUT route): no event, and
    # not counted with the unmapped ones
    left_out: list = field(default_factory=list)

    def files(self) -> list:
        """(event id, attachments) for each event that has files to carry: an
        observation's own go on its event, and the waypoint's go on the first."""
        out = []
        for i, ev in enumerate(self.events):
            own = list(self.observation_attachments.get(ev["id"]) or [])
            mine = (list(self.attachments) if i == 0 else []) + own
            if mine:
                out.append((ev["id"], mine))
        return out


SUBJECT_CONTENT_TYPE = "observations.subject"


def reported_by(subject_id: str | None) -> dict | None:
    """The value ER's events API takes for `reported_by` when it is a subject."""
    return (
        {"id": subject_id, "content_type": SUBJECT_CONTENT_TYPE} if subject_id else None
    )


def leg_fallback_subject(leg: dict, resolver: Resolver) -> str | None:
    """Who reported an observation whose observer has no subject: the leg's
    leader, else its first member, whichever has a subject."""
    members = sorted(leg.get("members") or [], key=lambda m: not m.get("leader"))
    for m in members:
        s = resolver.subjects.get(m.get("employee_uuid"))
        if s:
            return s
    return None


def build_waypoint(
    bundle: Bundle,
    w: dict,
    segment_id: str | None,
    ns,
    resolver: Resolver,
    fallback_time: str | None,
    fallback_subject: str | None = None,
) -> WaypointPlan | None:
    """fallback_subject reports an observation whose own observer has no
    subject (see leg_fallback_subject). segment_id is None for an independent
    incident: the same events, on no patrol."""
    observations = [(g, o) for g in w["observation_groups"] for o in g["observations"]]
    if not observations:
        return None
    model = norm_model(w.get("configurable_model_uuid"))
    routed = bool(resolver.event_type_routes)
    left_out, no_route = [], []
    if routed:
        # what the load chose to leave out is as if SMART had not recorded it,
        # and so is an observation no set has an event type for: the
        # collection is for the observations that are written
        kept = []
        for g, o in observations:
            chosen = resolver.event_type_routes.get((model, o["category_hkey"]))
            if chosen is None:
                no_route.append(o["uuid"])
            elif chosen.left_out:
                left_out.append(o["uuid"])
            else:
                kept.append((g, o))
        observations = kept
        if not observations:
            return WaypointPlan(w["uuid"], None, [], [], no_route, left_out=left_out)
    base: dict = {"time": w.get("time") or fallback_time}
    if base["time"]:
        # The events API shows sort_at as updated_at and orders the feed by
        # it. das keeps a value sent on create, so a migrated event sorts by
        # its SMART time and not by the day of the load. das sets it to the
        # current time again when a file, a note or a child event is added.
        base["sort_at"] = base["time"]
    incident = segment_id is None
    if not incident:
        base["patrol_segments"] = [segment_id]
    # what of the waypoint itself each of its events carries
    smart = {"waypoint_uuid": w["uuid"]}
    if incident:
        smart["incident_id"] = w.get("id")
        if w.get("incident_type"):
            smart["incident_type"] = w["incident_type"]
    if w.get("location"):
        lon, lat = w["location"]
        base["location"] = {"latitude": lat, "longitude": lon}
    parent = None
    if len(observations) > 1 and resolver.collection_type:
        parent = {
            **base,
            "id": er_id(ns, "incident", w["uuid"]),
            "event_type": resolver.collection_type,
            "title": f"SMART {'incident' if incident else 'waypoint'} {w.get('id') or w['uuid']}",
            "event_details": {"smart_": dict(smart)},
        }
    events, unmapped, own_files, polygons_dropped, routes = [], no_route, {}, [], []
    for g, o in observations:
        if routed:
            chosen = resolver.event_type_routes.get((model, o["category_hkey"]))
            etype = chosen.value if chosen else None
        else:
            etype = resolver.event_types.get(o["category_hkey"])
        if not etype:
            unmapped.append(o["uuid"])
            continue
        details = {
            a["key"]: event_value(a)
            for a in o["attributes"]
            if event_value(a) is not None
        }
        details["smart_"] = {
            **smart,
            "observation_uuid": o["uuid"],
            "group_uuid": g["uuid"],
        }
        if model:
            # the configurable model SMART recorded the waypoint with
            details["smart_"]["configurable_model_uuid"] = model
        if routed:
            details["smart_"]["event_type_route"] = chosen.rule
            routes.append(chosen.rule)
        variants = resolver.event_type_variants.get(
            etype if routed else o["category_hkey"]
        )
        if variants:
            # SMART does not record which form an observation was made on: the
            # type is the widest of these, and this lets the events be found
            details["smart_"]["event_type_chosen_from"] = list(variants)
        ev = {
            **base,
            "id": er_id(ns, "event", o["uuid"]),
            "event_type": etype,
            "event_details": details,
        }
        if etype in resolver.polygon_types:
            # das refuses a location on an event of a polygon type: the event
            # takes a geometry, and its details keep where the waypoint was
            ev.pop("location", None)
            geometry, reason = event_geometry(o, w.get("location"))
            if geometry:
                ev["geometry"] = geometry
            synthetic = bool(geometry) and reason is not None
            details["smart_"]["synthetic_geometry"] = synthetic
            if synthetic:
                details["smart_"]["synthetic_geometry_reason"] = reason
            if w.get("location"):
                lon, lat = w["location"]
                details["smart_"]["waypoint_location"] = {
                    "longitude": lon,
                    "latitude": lat,
                }
        elif has_polygon(o):
            # das refuses a geometry on an event of a point type
            polygons_dropped.append(o["uuid"])
        rb = reported_by(
            resolver.subjects.get(o.get("employee_uuid")) or fallback_subject
        )
        if rb:
            ev["reported_by"] = rb
        if parent:
            ev["collection"] = {"id": parent["id"]}
        if o.get("attachments"):
            own_files[ev["id"]] = list(o["attachments"])
        events.append(ev)
    if parent and events and events[0].get("reported_by"):
        parent["reported_by"] = events[0][
            "reported_by"
        ]  # the group reports as its first observation
    return WaypointPlan(
        w["uuid"],
        parent,
        events,
        list(w.get("attachments") or []),
        unmapped,
        own_files,
        polygons_dropped,
        routes,
        left_out,
    )


@dataclass
class TrackBatch:
    member_uuid: str
    leg_day_uuid: str
    start: str
    end: str
    observations: list
    interpolated: bool


def track_member(leg: dict) -> str | None:
    """Whose track it is: the leg leader, else the first member."""
    members = leg.get("members") or []
    leader = next((m for m in members if m["leader"]), None)
    pick = leader or (members[0] if members else None)
    return pick["employee_uuid"] if pick else None


def _spread(day: DayTimes, n: int) -> list:
    if n == 1:
        return [day.start.isoformat()]
    step = (day.end - day.start) / (n - 1)
    return [(day.start + step * i).isoformat() for i in range(n)]


def _timed_tracks(lt: LegTimes, by_day: dict):
    """Each track of the leg that has points, a day at a time, as (day, track,
    coordinates, times, recorded). A track SMART recorded no times for takes
    times spread over its day."""
    for day in lt.days:
        tracks = by_day.get(day.leg_day_uuid, []) if day.leg_day_uuid else []
        coords_of = {
            id(t): [c for p in t.get("parts") or [] for c in p.get("coordinates") or []]
            for t in tracks
        }
        # untimed tracks of a day are spread as one sequence, so no two of
        # their points share a time (das keeps one point per source and time)
        untimed = [t for t in tracks if not fully_timed(t) and coords_of[id(t)]]
        spread = iter(_spread(day, sum(len(coords_of[id(t)]) for t in untimed)))
        for t in tracks:
            coords = coords_of[id(t)]
            if not coords:
                continue
            recorded = fully_timed(t)
            times = (
                [x for p in t["parts"] for x in p["times"]]
                if recorded
                else [next(spread) for _ in coords]
            )
            yield day, t, coords, times, recorded


def build_track_batches(leg: dict, lt: LegTimes, by_day: dict) -> list:
    member = track_member(leg)
    if member is None:
        return []
    out = []
    for day, t, coords, times, recorded in _timed_tracks(lt, by_day):
        obs = [
            {
                "recorded_at": ts,
                "location": {"latitude": c[1], "longitude": c[0]},
                "additional": {
                    "smart_leg_day_uuid": day.leg_day_uuid,
                    "smart_track_uuid": t.get("uuid"),
                },
            }
            for c, ts in zip(coords, times, strict=True)
        ]
        out.append(
            TrackBatch(
                member,
                day.leg_day_uuid,
                day.start.isoformat(),
                day.end.isoformat(),
                obs,
                not recorded,
            )
        )
    return out


def _on_earth(c) -> bool:
    try:
        return -180 <= c[0] <= 180 and -90 <= c[1] <= 90
    except (TypeError, IndexError):
        return False


def leg_locations(lt: LegTimes, by_day: dict) -> tuple:
    """Where the leg started and ended: the earliest and the latest point of
    its track, by the times the track import gives them, each as das takes a
    point. (None, None) for a leg with no track, which SMART gives no place."""
    points = [
        (parse_ts(ts), c)
        for _day, _t, coords, times, _recorded in _timed_tracks(lt, by_day)
        for c, ts in zip(coords, times, strict=True)
        if _on_earth(c)
    ]
    if not points:
        return None, None
    first = min(points, key=lambda p: p[0])[1]
    last = max(points, key=lambda p: p[0])[1]

    def point(c):
        return {"latitude": c[1], "longitude": c[0]}

    return point(first), point(last)
