"""`import-patrols`: write a bundle's patrol history into EarthRanger.

Preflight first (blocking findings stop the run, or with --allow-blocking
skip the affected patrols). Retired members are reactivated for the run and
retired again at the end. Each patrol is isolated: a failure is recorded with
its reason and the run moves on. Per patrol, three stages (patrol, events,
tracks) are recorded in the ledger so a re-run skips what is done. The patrol
is read before it is written; its events are not probed one by one: the
patrol read already lists the events on its segments, and a duplicate id (das
answers it with a 500, not a 409) is recovered by reading that one event.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from erclient.er_errors import ERClientException

from .bundle import Bundle
from .er_patrol_api import SOURCE_PROVIDER
from .event_type_routes import norm_model
from .import_ledger import ImportLedger
from .patrol_times import tracks_by_day
from .preflight import PreflightReport, run_preflight
from .smart_to_er_patrol_schema import build_patrol_types, build_team_requirements
from .er_patrol_api import ERPatrolAPI
from .smart_to_er_patrols import (
    NOT_A_POLYGON,
    Resolver,
    build_patrol,
    build_track_batches,
    build_waypoint,
    leg_fallback_subject,
)

logger = logging.getLogger(__name__)
OBSERVATION_BATCH = 1000


@dataclass
class ImportOptions:
    since: date | None = None
    until: date | None = None
    patrols: tuple = ()
    limit: int | None = None
    skip_events: bool = False
    skip_tracks: bool = False
    skip_incidents: bool = False
    allow_blocking: bool = False
    event_type_prefix: str | None = None
    # several sets of event types to route observations across, in place of
    # the one prefix (event_type_routes.EventTypeSet each)
    event_type_sets: tuple = ()
    # configurable models whose waypoints' observations are not imported
    skip_models: tuple = ()
    # a patrol with no observation belongs to no model: its own choice
    skip_patrols_without_observations: bool = False
    event_type_version: str = "v2"
    timezone: str | None = None
    workers: int = 1


@dataclass
class ImportResult:
    imported: list = field(default_factory=list)
    skipped: dict = field(default_factory=dict)
    failed: dict = field(default_factory=dict)
    report: PreflightReport | None = None
    stopped: bool = False
    stopped_early: bool = (
        False  # a stop event ended the run before every patrol was tried
    )
    counts: Counter = field(default_factory=Counter)
    incidents_imported: list = field(default_factory=list)
    incidents_failed: dict = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return 2 if self.stopped else 1 if self.failed or self.incidents_failed else 0


def select_patrols(bundle: Bundle, opts: ImportOptions) -> list:
    wanted = {w.lower() for w in opts.patrols}
    out = []
    for p in bundle.patrols:
        if wanted and not ({(p.get("id") or "").lower(), p["uuid"].lower()} & wanted):
            continue
        start = date.fromisoformat(p["start_date"]) if p.get("start_date") else None
        if opts.since and (start is None or start < opts.since):
            continue
        if opts.until and (start is None or start > opts.until):
            continue
        out.append(p)
    return out[: opts.limit] if opts.limit else out


def _resolver(api, bundle: Bundle, report: PreflightReport) -> tuple:
    """(Resolver, member uuid -> the whole subject dict)."""
    subjects = {
        (s.get("additional") or {}).get("smart_member_id"): s
        for s in api.list_subjects()
        if (s.get("additional") or {}).get("smart_member_id")
    }
    teams_on_site = {}
    for t in (api.get_patrol_config() or {}).get("teams") or []:
        for k in ("display", "value"):
            if t.get(k):
                teams_on_site[t[k].strip().lower()] = t["id"]
    teams = {
        r.uuid: teams_on_site[r.name.strip().lower()]
        for r in build_team_requirements(bundle)
        if r.name.strip().lower() in teams_on_site
    }
    return Resolver(
        subjects={m: s["id"] for m, s in subjects.items()},
        teams=teams,
        patrol_types={p.transport_uuid: p.value for p in build_patrol_types(bundle)},
        event_types=dict(report.event_types_map),
        polygon_types=set(report.polygon_event_types),
        event_type_variants=dict(report.event_type_variants),
        event_type_routes=dict(report.event_type_routes),
        collection_type=None,
    ), subjects


def _reactivate(api, ledger: ImportLedger, subjects: dict, patrols: list) -> None:
    needed = {
        subjects[m["employee_uuid"]]["id"]
        for p in patrols
        for leg in p["legs"]
        for m in leg["members"]
        if m["employee_uuid"] in subjects
        and not subjects[m["employee_uuid"]].get("is_active", True)
    }
    before = set(ledger.reactivated())
    # recorded before any PATCH: a failure partway still retires every one
    ledger.set_reactivated(sorted(needed | before))
    for sid in sorted(needed - before):
        api.patch_subject(sid, {"is_active": True})


def _retire(api, ledger: ImportLedger) -> None:
    for sid in ledger.reactivated():
        api.patch_subject(sid, {"is_active": False})
    ledger.set_reactivated([])


def _import_patrol_stage(api, plan, patrol: dict) -> dict:
    """Create or refresh the patrol. Returns the events already on its
    segments (by id, as the patrol read lists them), so the events stage
    need not probe them one by one."""
    body = plan.patrol
    existing = api.get_patrol(body["id"])
    if existing is None:
        api.create_patrol(body)
        return {}
    have = {s.get("id") for s in existing.get("patrol_segments") or []}
    missing = [i for i in plan.segment_ids.values() if i not in have]
    if missing:
        raise RuntimeError(
            f"patrol {patrol.get('id')} is on the site without {len(missing)} of "
            "its segments; das cannot add a segment with a given id to an existing "
            f"patrol. Delete patrol {body['id']} in EarthRanger and run again."
        )
    api.patch_patrol(body["id"], {k: v for k, v in body.items() if k != "id"})
    return ERPatrolAPI.events_of(existing)


def _located(plan) -> list:
    """The planned segments that have a place to start and end, as a patch."""
    return [
        {k: seg[k] for k in ("id", "start_location", "end_location")}
        for seg in plan.patrol["patrol_segments"]
        if seg.get("start_location")
    ]


def _fill_locations(api, plan, counts) -> None:
    """The locations stage alone, for a patrol a version before leg locations
    put on the site: one patch of the legs that have a track, and nothing
    else of the patrol is sent again."""
    located = _located(plan)
    if located:
        api.patch_patrol(plan.patrol["id"], {"patrol_segments": located})
        counts["legs_located_backfilled"] += len(located)


def _backfill_reported_by(api, planned: list, known: dict, counts) -> None:
    """Events already on the site: count the reporter each one has, and give
    each one that has none the value this run plans for it. Every candidate
    is checked, since a fill that failed part way must finish on the next
    run; the patrol read does not say what an event's `reported_by` is, so
    each is read first. A reporter counts only once the site confirms it,
    read or patched, so a patch that fails leaves the count where it was.
    The ledger's `reporters` stage, set only once every candidate is done,
    keeps a later run from paying those reads again."""
    for ev in planned:
        cur = known.get(ev["id"])
        if cur is None:
            continue
        if "reported_by" not in cur:
            cur = api.get_event(ev["id"]) or {}
        if cur.get("reported_by"):
            counts["events_reported_by"] += 1
            continue
        if not ev.get("reported_by"):
            continue
        api.patch_event(ev["id"], {"reported_by": ev["reported_by"]})
        counts["events_reported_by_backfilled"] += 1
        counts["events_reported_by"] += 1


def _count_routes(counts, wp) -> None:
    """With event type routes: the events each rule chose the type of, and the
    observations chosen not to be loaded."""
    for rule in wp.routes:
        counts[f"events_route_{rule}"] += 1
    counts["observations_left_out"] += len(wp.left_out)


def _observation_keys(waypoints) -> list:
    return [
        (norm_model(w.get("configurable_model_uuid")), o["category_hkey"])
        for w in waypoints
        for g in w["observation_groups"]
        for o in g["observations"]
    ]


def _writable(key: tuple, routes: dict) -> bool:
    """With event type routes: this (model, category) has an event type to be
    written with. One left out by choice has not, nor has one with no route."""
    r = routes.get(key)
    return r is not None and not r.left_out


def _left_out_count(keys, routes: dict) -> int:
    """How many of these observations the routes leave out by choice."""
    return sum(1 for k in keys if (r := routes.get(k)) is not None and r.left_out)


def _held(waypoints, routes: dict) -> list:
    """What of these waypoints a routed import does not write, for the ledger:
    each (model, category) with no writable route, as "model|category". A
    later run whose routes would write one of them does the work again."""
    return sorted(
        {
            f"{k[0] or ''}|{k[1]}"
            for k in _observation_keys(waypoints)
            if not _writable(k, routes)
        }
    )


def _now_writable(held: list, routes: dict, routing: bool, event_types: dict) -> bool:
    """Whether this run would write any of what an earlier, routed run held
    back: by its routes, or, for a run with the one prefix, by that prefix's
    event type for the category."""
    pairs = [(m or None, h) for m, _, h in (x.partition("|") for x in held)]
    if routing:
        return any(_writable(k, routes) for k in pairs)
    return any(h in event_types for _, h in pairs)


def _patrol_waypoints(p: dict) -> list:
    return [w for leg in p["legs"] for w in leg["waypoints"]]


def _none_writable(keys: list, routes: dict) -> bool:
    return bool(keys) and not any(_writable(k, routes) for k in keys)


def left_out_patrols(
    bundle: Bundle,
    routes: dict,
    skip_without_observations: bool = False,
    routing: bool | None = None,
) -> set:
    """The patrols a routed import does not create, by uuid: those none of
    whose observations would be written, each being left out by choice (a
    LEFT_OUT route in preflight's event_type_routes) or without a route; and,
    when asked, those with no observation at all. A patrol with one
    observation to write is loaded, with its track.

    routing: whether the import routes at all (several event type sets);
    taken from the routes when not given. Without routing only the patrols
    with no observation can be left out."""
    routing = bool(routes) if routing is None else routing
    out = set()
    for p in bundle.patrols:
        keys = _observation_keys(w for leg in p["legs"] for w in leg["waypoints"])
        if (skip_without_observations and not keys) or (
            routing and _none_writable(keys, routes)
        ):
            out.add(p["uuid"])
    return out


def left_out_incidents(
    bundle: Bundle, routes: dict, routing: bool | None = None
) -> set:
    """The independent incidents none of whose observations a routed import
    would write (left_out_patrols)."""
    routing = bool(routes) if routing is None else routing
    return {
        w["uuid"]
        for w in bundle.incidents
        if routing and _none_writable(_observation_keys([w]), routes)
    }


def _count_polygons(counts, wp) -> None:
    """Count the waypoint's events by the geometry they carry: SMART's own
    polygon, one drawn around a point-only observation, and the polygons
    left out because the site's event type is a point type."""
    for ev in wp.events:
        if "geometry" not in ev:
            continue
        smart = ev["event_details"]["smart_"]
        if not smart.get("synthetic_geometry"):
            counts["events_polygon"] += 1
            continue
        counts["events_polygon_synthetic"] += 1
        if smart.get("synthetic_geometry_reason") == NOT_A_POLYGON:
            # of those: SMART had a shape, with too few points for a polygon
            counts["events_polygon_synthetic_not_a_polygon"] += 1
    if wp.polygons_dropped:
        counts["events_polygon_left_out"] += len(wp.polygons_dropped)


def _planned_events(bundle, patrol, plan, ns, resolver) -> list:
    """The events this run would write for the patrol, with their reporters."""
    out = []
    for leg in patrol["legs"]:
        seg_id = plan.segment_ids[leg["uuid"]]
        lt = plan.leg_times[leg["uuid"]]
        day_start = {d.leg_day_uuid: d.start.isoformat() for d in lt.days}
        fallback = leg_fallback_subject(leg, resolver)
        for w in leg["waypoints"]:
            wp = build_waypoint(bundle, w, seg_id, ns, resolver, day_start.get(w["leg_day_uuid"]), fallback)
            if wp is not None:
                out += ([wp.parent] if wp.parent else []) + wp.events
    return out


def _fill_reporters(api, bundle, patrol, plan, ns, resolver, counts, known: dict | None) -> None:
    """The reporters stage alone, for a patrol whose events are on the site
    from a version that wrote none: one patrol read, then the fill."""
    if known is None:
        known = ERPatrolAPI.events_of(api.get_patrol(plan.patrol["id"]))
    _backfill_reported_by(api, _planned_events(bundle, patrol, plan, ns, resolver), known, counts)


def _landed(counts, ev: dict) -> None:
    """An event is on the site: count its reporter with it."""
    if ev.get("reported_by"):
        counts["events_reported_by"] += 1


def _create_event_safely(api, ev: dict, counts) -> dict:
    """POST one event. das answers a duplicate id with a 500; when that
    happens the event is on the site (for example after a patrol was deleted
    by hand but its events were not), so read it and carry on."""
    try:
        created = api.create_event(ev)
        counts["events_created"] += 1
        _landed(counts, ev)
        return created
    except ERClientException:
        existing = api.get_event(ev["id"])
        if existing is None:
            raise
        counts["events_existing"] += 1
        if ev.get("reported_by") and not existing.get("reported_by"):
            # an orphan from a version that wrote no reporter: this is its one visit
            api.patch_event(ev["id"], {"reported_by": ev["reported_by"]})
            counts["events_reported_by_backfilled"] += 1
            existing = {**existing, "reported_by": ev["reported_by"]}
        _landed(counts, existing)   # the reporter the site has, read or just written
        return existing


# das spends ~0.5 s per event on a list POST; 20 keeps a list well under a
# 30 s gateway timeout, past which das may commit after the client gave up.
EVENT_BATCH = 20


def _post_event_lists(api, events: list, counts, patrol_id=None) -> tuple[dict, list]:
    """Create `events` with as few requests as possible: lists of EVENT_BATCH.
    A list das rejects (one invalid item, or a duplicate id answered with a
    500) is redone one event at a time, so one bad observation costs only
    its own patrol a slower path, not the whole run. An event das still
    rejects singly is logged and skipped so the rest of the patrol lands;
    returns (created, failed_ids)."""
    created: dict = {}
    failed: list = []
    for i in range(0, len(events), EVENT_BATCH):
        chunk = events[i : i + EVENT_BATCH]
        try:
            for ev in api.create_events(chunk):
                created[ev["id"]] = ev
            counts["events_created"] += len(chunk)
            for ev in chunk:
                _landed(counts, ev)
        except ERClientException:
            logger.info(
                "patrol %s: event list rejected; posting %d events singly",
                patrol_id,
                len(chunk),
            )
            for ev in chunk:
                try:
                    created[ev["id"]] = _create_event_safely(api, ev, counts)
                except ERClientException as exc:
                    logger.warning(
                        "patrol %s: event %s rejected: %s", patrol_id, ev["id"], exc
                    )
                    failed.append(ev["id"])
    return created, failed


def _import_events(
    api, bundle, patrol, plan, ns, resolver, ledger, counts, known: dict | None
) -> None:
    if known is None:  # patrol stage done in an earlier run: one read, not N
        known = ERPatrolAPI.events_of(api.get_patrol(plan.patrol["id"]))
    attached = set(ledger.ids(patrol["uuid"]).get("attached", []))
    parents, children, waypoints = [], [], []
    for leg in patrol["legs"]:
        seg_id = plan.segment_ids[leg["uuid"]]
        lt = plan.leg_times[leg["uuid"]]
        day_start = {d.leg_day_uuid: d.start.isoformat() for d in lt.days}
        fallback = leg_fallback_subject(leg, resolver)
        for w in leg["waypoints"]:
            wp = build_waypoint(
                bundle, w, seg_id, ns, resolver, day_start.get(w["leg_day_uuid"]), fallback
            )
            if wp is None:
                continue
            counts["observations_unmapped"] += len(wp.unmapped)
            _count_routes(counts, wp)
            _count_polygons(counts, wp)
            waypoints.append((w, wp))
            if wp.parent and wp.parent["id"] not in known:
                parents.append(wp.parent)
            children += [e for e in wp.events if e["id"] not in known]
    planned = [ev for _, wp in waypoints for ev in ([wp.parent] if wp.parent else []) + wp.events]
    counts["events_existing"] += sum(1 for ev in planned if ev["id"] in known)
    _backfill_reported_by(api, planned, known, counts)   # counts the reporters the site confirms
    # parents first: a child names its collection by id, so the parent must
    # exist before the child's list is written
    on_site, failed = _post_event_lists(api, parents, counts, patrol.get("id"))
    more, more_failed = _post_event_lists(api, children, counts, patrol.get("id"))
    on_site.update(more)
    failed += more_failed
    for w, wp in waypoints:
        if wp.events and wp.events[0]["id"] in failed:
            continue  # nothing to attach to; the patrol is reported failed below
        _attach(api, bundle, wp, w, on_site, attached, ledger, patrol, counts)
    if failed:
        raise RuntimeError(
            f"{len(failed)} event(s) rejected by EarthRanger: {', '.join(failed[:5])}"
        )


def _attach_files(api, bundle, event_id, files, on_site, counts, what: str) -> None:
    """Put one event's files on it, but for those it already has. `what`
    names the patrol or incident in the log."""
    event = on_site.get(event_id)
    if event is None:  # existing event: its file list guards a ledger-less re-run
        event = api.get_event(event_id) or {}
    have = {f.get("filename") for f in event.get("files") or []}
    for a in files:
        if Path(a["path"]).name in have or a.get("filename") in have:
            counts["attachments_existing"] += 1
            continue
        with bundle.attachment_file(a) as path:
            if path is None:
                counts["attachments_missing"] += 1
                logger.warning("%s: attachment missing from the bundle: %s", what, a["path"])
                continue
            if (
                path.stat().st_size == 0
            ):  # SMART kept a zero-length photo; ER rejects an empty upload
                counts["attachments_empty"] += 1
                logger.warning("%s: attachment is empty in the bundle: %s", what, a["path"])
                continue
            # under the name SMART has: a fetched copy may be stored under another
            api.attach_file(event_id, str(path), a.get("filename", ""))
            counts["attachments_posted"] += 1


def _attach(api, bundle, wp, w, on_site, attached, ledger, patrol, counts) -> None:
    """A waypoint's files go on its first event, and an observation's own on
    that observation's event."""
    files = wp.files()
    if not files or w["uuid"] in attached:
        return
    for event_id, mine in files:
        _attach_files(api, bundle, event_id, mine, on_site, counts, f"patrol {patrol.get('id')}")
    ledger.add_id(patrol["uuid"], "attached", w["uuid"])


# ---- independent incidents: a waypoint's events, on no patrol

INCIDENT_BATCH = 20   # incidents written, and recorded in the ledger, together


def select_incidents(bundle: Bundle, opts: ImportOptions) -> list:
    """The incidents this run is for. Naming patrols (--patrol) asks for those
    patrols and nothing else; the dates select an incident by its own."""
    if opts.skip_incidents or opts.skip_events or opts.patrols:
        return []
    out = []
    for w in bundle.incidents:
        day = date.fromisoformat(w["time"][:10]) if w.get("time") else None
        if opts.since and (day is None or day < opts.since):
            continue
        if opts.until and (day is None or day > opts.until):
            continue
        out.append(w)
    return out


def _import_incident_batch(api, bundle, batch, ns, resolver, ledger, counts) -> dict:
    """Write a batch of incidents: every event of the batch in as few lists as
    possible, then each event's files. Returns {incident uuid: error} for
    those that did not land whole; the rest are recorded done.

    Nothing is read first. An event already on the site answers the list with
    das's duplicate-id 500, and the list is then redone one event at a time,
    where each duplicate is read and kept (_post_event_lists)."""
    errors: dict = {}
    plans = []
    for w in batch:
        if not w.get("time"):
            errors[w["uuid"]] = "the incident has no time; EarthRanger needs one for an event"
            continue
        wp = build_waypoint(bundle, w, None, ns, resolver, None)
        if wp is None:
            counts["incidents_without_observations"] += 1
            plans.append((w, None))
            continue
        counts["observations_unmapped"] += len(wp.unmapped)
        _count_routes(counts, wp)
        _count_polygons(counts, wp)
        plans.append((w, wp))
    parents = [wp.parent for _, wp in plans if wp and wp.parent]
    children = [ev for _, wp in plans if wp for ev in wp.events]
    on_site, failed = _post_event_lists(api, parents, counts, "incidents")
    more, more_failed = _post_event_lists(api, children, counts, "incidents")
    on_site.update(more)
    failed = set(failed) | set(more_failed)
    done = []
    for w, wp in plans:
        if wp is None:
            done.append(w["uuid"])
            continue
        bad = [e["id"] for e in ([wp.parent] if wp.parent else []) + wp.events if e["id"] in failed]
        if bad:
            errors[w["uuid"]] = f"{len(bad)} event(s) rejected by EarthRanger: {', '.join(bad[:5])}"
            continue
        try:
            attached = ledger.incident_attached(w["uuid"])
            for event_id, mine in wp.files():
                if event_id in attached:
                    continue
                _attach_files(api, bundle, event_id, mine, on_site, counts, f"incident {w.get('id')}")
                ledger.add_incident_attached(w["uuid"], event_id)
        except Exception as e:  # one incident's files must not stop the others
            logger.exception("incident %s: attachments failed", w.get("id"))
            errors[w["uuid"]] = f"{type(e).__name__}: {e}"
            continue
        done.append(w["uuid"])
    routes = resolver.event_type_routes or {}
    ledger.mark_incidents(
        done, {w["uuid"]: _held([w], routes) for w in batch} if routes else None
    )
    counts["incidents_imported"] += len(done)
    return errors


def _get_or_create_source(api, mid: str, member_uuid: str, sources: dict, lock) -> str:
    with lock:
        if mid in sources:
            return sources[mid]
    src = api.get_source(mid)
    if src is None:
        try:
            src = api.create_source(
                {
                    "provider": SOURCE_PROVIDER,
                    "manufacturer_id": mid,
                    "source_type": "tracking-device",
                    "model_name": "SMART patrol track",
                    "additional": {"smart_member_id": member_uuid},
                }
            )
        except ERClientException:
            src = api.get_source(mid)  # another worker created it first
            if src is None:
                raise
    with lock:
        sources.setdefault(mid, src["id"])
        return sources[mid]


def _import_tracks(api, patrol, plan, by_day, subjects, counts, sources, lock) -> None:
    for leg in patrol["legs"]:
        for batch in build_track_batches(leg, plan.leg_times[leg["uuid"]], by_day):
            subject = subjects.get(batch.member_uuid)
            if subject is None:
                counts["tracks_without_subject"] += 1
                continue
            mid = f"smart:{batch.member_uuid}"
            source_id = _get_or_create_source(
                api, mid, batch.member_uuid, sources, lock
            )
            obs = [{**o, "source": source_id} for o in batch.observations]
            for i in range(0, len(obs), OBSERVATION_BATCH):
                api.post_observations(obs[i : i + OBSERVATION_BATCH])
            # after the points: das then skips its per-point subject-source
            # lookup and status task, and recomputes once for the whole range
            api.assign_source(subject["id"], source_id, batch.start, batch.end)
            counts["track_points"] += len(obs)


def _import_one(
    api,
    bundle,
    p,
    *,
    want,
    ledger,
    ns,
    resolver,
    subjects,
    tz,
    importer_version,
    sources,
    sources_lock,
) -> tuple:
    """Import one patrol through its remaining stages. Returns
    (patrol uuid, counts for this patrol, error text or None)."""
    counts: Counter = Counter()
    done = ledger.stages(p["uuid"])
    if want <= done:
        return p["uuid"], counts, None
    logger.info("patrol %s: starting", p.get("id"))
    try:
        # this patrol's tracks only: a bundle's tracks are too many to hold at once,
        # and a track that cannot be read is this patrol's failure, not the run's
        by_day = tracks_by_day(bundle.tracks.for_patrol(p["uuid"]))
        plan = build_patrol(bundle, p, ns, resolver, tz, by_day, importer_version)
        known: set | None = None
        if "patrol" not in done:
            known = _import_patrol_stage(api, plan, p)
            ledger.done(p["uuid"], "patrol", patrol_id=plan.patrol["id"])
            ledger.done(p["uuid"], "locations")  # the patrol body carries them
            counts["legs_located"] += len(_located(plan))
        elif "locations" in want and "locations" not in done:
            _fill_locations(api, plan, counts)
            ledger.done(p["uuid"], "locations")
        if "events" in want and "events" not in done:
            _import_events(api, bundle, p, plan, ns, resolver, ledger, counts, known)
            # what a routed import did not write of this patrol: a later run
            # that would write it opens the stage again (run_import)
            routes = resolver.event_type_routes or {}
            held = _held(_patrol_waypoints(p), routes) if routes else []
            if held:
                ledger.done(p["uuid"], "events", held=held)
            else:
                ledger.done(p["uuid"], "events")
                ledger.drop_id(p["uuid"], "held")
            ledger.drop_id(p["uuid"], "attached")
            ledger.done(p["uuid"], "reporters")   # written with reported_by, or filled in
        elif "reporters" in want and "reporters" not in done:
            # events written by a version before reported_by: fill it, with no other replay
            _fill_reporters(api, bundle, p, plan, ns, resolver, counts, known)
            ledger.done(p["uuid"], "reporters")
        if "tracks" in want and "tracks" not in done:
            _import_tracks(
                api, p, plan, by_day, subjects, counts, sources, sources_lock
            )
            ledger.done(p["uuid"], "tracks")
        return p["uuid"], counts, None
    except Exception as e:  # one patrol's failure must not stop the run
        logger.exception("patrol %s failed", p.get("id"))
        return p["uuid"], counts, f"{type(e).__name__}: {e}"


def run_import(
    api,
    bundle: Bundle,
    *,
    endpoint: str,
    ledger: ImportLedger,
    opts: ImportOptions,
    ns,
    importer_version: str,
    report: PreflightReport | None = None,
    api_factory: Callable[[], Any] | None = None,
    progress: Callable[[dict], None] | None = None,
    stop: threading.Event | None = None,
) -> ImportResult:
    result = ImportResult()
    if report is None:
        report = run_preflight(
            api,
            bundle,
            timezone=opts.timezone,
            event_type_prefix=opts.event_type_prefix,
            event_type_version=opts.event_type_version,
            event_type_sets=opts.event_type_sets,
            skip_models=opts.skip_models,
        )
    result.report = report
    if report.blocking and not opts.allow_blocking:
        result.stopped = True
        return result
    incidents = select_incidents(bundle, opts)
    routes = report.event_type_routes
    routing = bool(opts.event_type_sets or report.routing)

    def not_written(keys: list) -> None:
        # of a patrol or incident that is not created: what was left out by
        # choice, and what no set has an event type for
        n = _left_out_count(keys, routes)
        result.counts["observations_left_out"] += n
        result.counts["observations_unmapped"] += len(keys) - n

    gone = left_out_patrols(
        bundle, routes, opts.skip_patrols_without_observations, routing
    )
    gone_incidents = left_out_incidents(bundle, routes, routing)
    for w in incidents:
        if w["uuid"] in gone_incidents:
            result.counts["incidents_left_out"] += 1
            not_written(_observation_keys([w]))
    incidents = [w for w in incidents if w["uuid"] not in gone_incidents]
    # an incident done while some of its observations were not written, which
    # this run's routes would now write: to do again. Its events on the site
    # are kept; the ones held back are added.
    held = ledger.incidents_held()
    again = [
        w["uuid"]
        for w in incidents
        if _now_writable(
            held.get(w["uuid"], []), routes, routing, report.event_types_map
        )
    ]
    if again:
        ledger.reopen_incidents(again)
        result.counts["incidents_reopened"] = len(again)
    if report.blocking and incidents:
        # --allow-blocking skips the patrols a finding names. A finding that
        # blocks the site names every patrol, and which kind this is can no
        # longer be told here, so with any blocking finding no incident is written
        result.counts["incidents_blocked"] = len(incidents)
        incidents = []
    reasons: dict = {}
    for f in report.blocking:
        for p in f.affected_patrols:
            reasons.setdefault(p, []).append(f.code)
    selected = []
    want = (
        {"patrol", "locations"}
        | (set() if opts.skip_events else {"events", "reporters"})
        | (set() if opts.skip_tracks else {"tracks"})
    )
    # --limit counts patrols still to do, so successive runs move on
    pending = 0
    for p in select_patrols(bundle, replace(opts, limit=None)):
        if p["uuid"] in gone:
            # not this load's to write: left out before the blocking findings,
            # which are about what is imported
            result.counts["patrols_left_out"] += 1
            not_written(_observation_keys(_patrol_waypoints(p)))
            continue
        if p["uuid"] in reasons:
            result.skipped[p["uuid"]] = "blocked by " + ", ".join(reasons[p["uuid"]])
            continue
        # events written while some observations were not, which this run's
        # routes would now write: the stage is to do again. The events on the
        # site are kept (their ids are the same); the ones held back are added.
        if (
            "events" in want
            and "events" in ledger.stages(p["uuid"])
            and _now_writable(
                ledger.ids(p["uuid"]).get("held") or [],
                routes,
                routing,
                report.event_types_map,
            )
        ):
            ledger.reopen(p["uuid"], "events", "reporters")
            result.counts["patrols_reopened"] += 1
        if not want <= ledger.stages(p["uuid"]):
            if opts.limit and pending >= opts.limit:
                continue
            pending += 1
        selected.append(p)
    resolver, subjects = _resolver(api, bundle, report)
    resolver.collection_type = api.collection_event_type()
    tz = ZoneInfo(bundle.manifest.timezone["name"])
    todo = [p for p in selected if not {"patrol"} <= ledger.stages(p["uuid"])]
    sources: dict = {}
    sources_lock = threading.Lock()
    per_patrol = dict(
        want=want,
        ledger=ledger,
        ns=ns,
        resolver=resolver,
        subjects=subjects,
        tz=tz,
        importer_version=importer_version,
        sources=sources,
        sources_lock=sources_lock,
    )

    already = sum(1 for p in selected if want <= ledger.stages(p["uuid"]))
    result.counts["already_imported"] = already
    incidents_done = ledger.incidents_done()
    incidents_todo = [w for w in incidents if w["uuid"] not in incidents_done]
    if opts.limit:   # --limit counts incidents still to do too, on their own
        incidents_todo = incidents_todo[: opts.limit]
    if incidents:
        result.counts["incidents_already_imported"] = len(incidents) - len(
            [w for w in incidents if w["uuid"] not in incidents_done]
        )
    incident_reasons: dict = {}
    reasons: dict = {}
    workers = max(1, opts.workers)
    local = threading.local()

    def worker(p, phase_want):
        if stop is not None and stop.is_set():
            return None
        if not hasattr(local, "api"):
            try:
                local.api = api_factory()
            except Exception as e:
                logger.exception("patrol %s: no EarthRanger client", p.get("id"))
                return p["uuid"], Counter(), f"{type(e).__name__}: {e}"
        return _import_one(local.api, bundle, p, **{**per_patrol, "want": phase_want})

    def run_phase(phase: str, phase_want: set) -> bool:
        """Walk every selected patrol for this phase's stages. False when a
        stop ended it before every patrol was tried."""
        tally = {
            "phase": phase,
            "total": len(selected),
            "done": 0,
            "failed": 0,
            "already_imported": already,
            # patrols this phase finds done in the ledger: they take no time,
            # so a rate must not count them (a continuation re-walks them)
            "phase_skipped": 0,
        }
        skips = {p["uuid"] for p in selected if phase_want <= ledger.stages(p["uuid"])}
        # track work goes by points, not patrols (a few patrols can hold most
        # of them): the points of the patrols this phase has tracks to write
        # for, and of those it has been through, for a caller's time left
        points: dict = {}
        if phase == "tracks":
            points = {
                p["uuid"]: bundle.tracks.points(p["uuid"])
                for p in selected
                if p["uuid"] not in skips and "patrol" in ledger.stages(p["uuid"])
            }
            tally.update(points_total=sum(points.values()), points_done=0)

        def record(outcome):
            uuid, counts, error = outcome
            result.counts.update(counts)
            if error:
                reasons.setdefault(uuid, []).append(error)
            tally["done"] += 1
            tally["phase_skipped"] += 1 if uuid in skips else 0
            if points:
                tally["points_done"] += points.get(uuid, 0)
            tally["failed"] += (
                1 if error or (phase == "tracks" and uuid in reasons) else 0
            )
            if progress:
                progress(dict(tally))

        if progress:
            progress(dict(tally))
        walk = []
        for p in selected:
            if phase == "tracks" and "patrol" not in ledger.stages(p["uuid"]):
                record(
                    (p["uuid"], Counter(), None)
                )  # never created: closes as failed with its first reason
            else:
                walk.append(p)
        if workers == 1 or api_factory is None:
            for p in walk:
                if stop is not None and stop.is_set():
                    return False
                record(
                    _import_one(api, bundle, p, **{**per_patrol, "want": phase_want})
                )
            return True
        complete = True
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            for outcome in pool.map(lambda p: worker(p, phase_want), walk):
                if outcome is None:
                    complete = False
                    continue
                record(outcome)
        except BaseException:
            # drop queued patrols; only running ones finish, then retire
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)
        return complete

    def run_incidents() -> bool:
        """Write the incidents, a batch at a time. False when a stop ended it
        before every incident was tried."""
        tally = {
            "phase": "incidents",
            "total": len(incidents),
            "done": len(incidents) - len(incidents_todo) if not opts.limit else 0,
            "failed": 0,
            "already_imported": result.counts.get("incidents_already_imported", 0),
            "phase_skipped": 0,
        }
        if opts.limit:
            tally["total"] = len(incidents_todo)
        if progress:
            progress(dict(tally))
        batches = [
            incidents_todo[i : i + INCIDENT_BATCH]
            for i in range(0, len(incidents_todo), INCIDENT_BATCH)
        ]

        def one(batch):
            if stop is not None and stop.is_set():
                return None
            client = api
            if workers > 1 and api_factory is not None:
                if not hasattr(local, "api"):
                    local.api = api_factory()
                client = local.api
            counts: Counter = Counter()
            try:
                errors = _import_incident_batch(client, bundle, batch, ns, resolver, ledger, counts)
            except Exception as e:  # a batch's failure must not stop the run
                logger.exception("incidents: a batch failed")
                errors = {w["uuid"]: f"{type(e).__name__}: {e}" for w in batch}
            return batch, counts, errors

        def record(outcome):
            batch, counts, errors = outcome
            result.counts.update(counts)
            incident_reasons.update(errors)
            tally["done"] += len(batch)
            tally["failed"] += len(errors)
            if progress:
                progress(dict(tally))

        if workers == 1 or api_factory is None:
            for batch in batches:
                outcome = one(batch)
                if outcome is None:
                    return False
                record(outcome)
            return True
        complete = True
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            for outcome in pool.map(one, batches):
                if outcome is None:
                    complete = False
                    continue
                record(outcome)
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)
        return complete

    try:
        # inside the try: whatever fails after this, the finally retires them
        _reactivate(api, ledger, subjects, todo)
        if not opts.skip_tracks:
            api.ensure_source_provider(SOURCE_PROVIDER, "SMART patrol import")
        # every patrol's events before any track: a large batch of points
        # slows the event writes that follow it (docs: load-performance)
        finished = run_phase("events", want - {"tracks"})
        if finished and incidents:
            # events too, so before the tracks for the same reason
            finished = run_incidents()
        if finished and "tracks" in want:
            finished = run_phase("tracks", {"tracks"})
        result.stopped_early = not finished
    finally:
        _retire(api, ledger)
    result.failed = {u: "; ".join(r) for u, r in reasons.items()}
    result.imported = [
        p["uuid"]
        for p in selected
        if p["uuid"] not in reasons and want <= ledger.stages(p["uuid"])
    ]
    result.incidents_failed = dict(incident_reasons)
    now_done = ledger.incidents_done()
    result.incidents_imported = [w["uuid"] for w in incidents if w["uuid"] in now_done]
    return result


def format_result(result: ImportResult, bundle: Bundle) -> str:
    ids = {p["uuid"]: p.get("id") or p["uuid"] for p in bundle.patrols}
    ids.update({w["uuid"]: w.get("id") or w["uuid"] for w in bundle.incidents})
    lines = [
        f"Imported {len(result.imported)}, skipped {len(result.skipped)}, "
        f"failed {len(result.failed)} patrol(s)."
    ]
    if bundle.incidents:
        lines.append(
            f"Imported {len(result.incidents_imported)} of {len(bundle.incidents)} "
            f"incident(s), failed {len(result.incidents_failed)}."
        )
    for k, v in sorted(result.counts.items()):
        lines.append(f"  {k}: {v}")
    for u, why in result.skipped.items():
        lines.append(f"skipped {ids.get(u, u)}: {why}")
    for u, why in result.failed.items():
        lines.append(f"FAILED {ids.get(u, u)}: {why}")
    for u, why in result.incidents_failed.items():
        lines.append(f"FAILED incident {ids.get(u, u)}: {why}")
    return "\n".join(lines)
