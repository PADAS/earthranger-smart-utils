"""`patrol-preflight`: a read-only check of an ER site against a smart-able
bundle, run before `import-patrols`. Each check returns findings; a blocking
finding names the patrols it affects so the importer can skip just those.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field

from .bundle import Bundle
from .choices import _fetch_existing, sanitize_choice_value
from .event_type_routes import (
    BASE,
    CATEGORY,
    LEFT_OUT,
    RULES,
    WAYPOINT_MODEL,
    norm_model,
    route,
)
from .smart_to_er_patrol_schema import (
    CHOICE_FIELD_CLASS,
    CHOICE_FIELD_MANDATE,
    CHOICE_FIELD_STATION,
    build_patrol_types,
    build_segment_schema,
    build_team_requirements,
    choice_value,
    custom_choice_field,
)
from .smart_to_er_patrols import (
    NOT_A_POLYGON,
    POLYGON_GEOMETRY,
    has_polygon,
    synthetic_reason,
)

logger = logging.getLogger(__name__)

BLOCKING, WARNING = "blocking", "warning"
MAX_EXAMPLES = 10


@dataclass
class Finding:
    code: str
    level: str
    message: str
    fix: str
    count: int = 0
    examples: list = field(default_factory=list)
    affected_patrols: list = field(default_factory=list)

    @classmethod
    def of(cls, code, level, message, fix, items=(), affected=()) -> Finding:
        items = [str(i) for i in items]
        return cls(
            code,
            level,
            message,
            fix,
            count=len(items),
            examples=items,  # all of them; the text report shows MAX_EXAMPLES
            affected_patrols=sorted(set(affected)),
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class PreflightContext:
    api: object
    bundle: Bundle
    timezone: str | None = None
    event_type_prefix: str | None = None
    event_type_version: str = "v2"
    # the site's sets of event types to route observations across (an
    # event_type_routes.EventTypeSet each); empty: one set, event_type_prefix
    event_type_sets: tuple = ()
    # configurable models whose waypoints' observations are not imported
    skip_models: tuple = ()
    cache: dict = field(default_factory=dict)

    def once(self, key: str, fn):
        """Site reads shared by several checks are made once per run."""
        if key not in self.cache:
            self.cache[key] = fn()
        return self.cache[key]


@dataclass
class PreflightReport:
    findings: list
    context: dict
    # observed category hkey -> the event type value import-patrols will use
    event_types_map: dict = field(default_factory=dict)
    # of those event types, the ones that are polygons on the site: their
    # events are written with a geometry and no location
    polygon_event_types: set = field(default_factory=set)
    # category hkey -> its variant event types on the site, for the categories
    # whose event type (in event_types_map) was chosen among them
    event_type_variants: dict = field(default_factory=dict)
    # With event type sets: (waypoint's model or None, category hkey) -> the
    # Route import-patrols will use. event_types_map is then empty, and
    # event_type_variants is keyed by the chosen event type, not the category.
    event_type_routes: dict = field(default_factory=dict)
    # With event type sets: how many observations each rule sent to each set,
    # how many have no route, and those of models that are not among the sets
    routing: dict = field(default_factory=dict)

    @property
    def blocking(self) -> list:
        return [f for f in self.findings if f.level == BLOCKING]

    @property
    def warnings(self) -> list:
        return [f for f in self.findings if f.level == WARNING]

    @property
    def exit_code(self) -> int:
        return 2 if self.blocking else 0

    @property
    def blocked_patrols(self) -> set:
        return {p for f in self.blocking for p in f.affected_patrols}


# ── bundle-only checks ───────────────────────────────────────────


def check_leg_span(ctx: PreflightContext) -> list:
    legs = [
        (p, leg)
        for p in ctx.bundle.patrols
        for leg in p["legs"]
        if leg.get("placeholder_dates")
    ]
    if not legs:
        return []
    days = sum(len(leg.get("days") or []) for _, leg in legs)
    return [
        Finding.of(
            "leg_span",
            WARNING,
            f"{len(legs)} leg(s) start on SMART's 1970-01-01 placeholder or span more "
            "than a year "
            f"({days} leg days as stored)",
            "Nothing to do: import-patrols keeps only the leg days with a track or a "
            "waypoint. "
            "To correct the dates, fix the leg in SMART and re-export.",
            [f"{p['id']} leg {leg.get('id')}" for p, leg in legs],
            affected=[p["uuid"] for p, _ in legs],
        )
    ]


def check_time_coverage(ctx: PreflightContext) -> list:
    tc = ctx.bundle.manifest.time_coverage or {}
    n = int(tc.get("date_only") or 0)
    if not n:
        return []
    return [
        Finding(
            "time_coverage",
            WARNING,
            f"{n} of {tc.get('leg_days')} leg days have no track, start/end time or "
            "timed waypoint; "
            "their segments will cover the whole day",
            "Nothing to do; the imported segment records time_source: date_only. "
            f"Coverage: track {tc.get('track')}, start/end {tc.get('leg_day_times')}, "
            f"waypoints {tc.get('waypoints')}, date only {n}.",
            count=n,
        )
    ]


def check_timezone(ctx: PreflightContext) -> list:
    tz = ctx.bundle.manifest.timezone or {}
    name, source = tz.get("name"), tz.get("source")
    ca_id = ctx.bundle.manifest.conservation_area.get("id", "")
    if ctx.timezone and ctx.timezone != name:
        return [
            Finding(
                "timezone",
                BLOCKING,
                f"timezone {ctx.timezone!r} is configured but the bundle was written "
                f"for {name!r} ({source})",
                "Re-export the bundle with the right zone: "
                f"SMART_ABLE_TIMEZONE={ctx.timezone} ./smart-able export {ca_id}",
            )
        ]
    if not ctx.timezone and source == "inferred":
        return [
            Finding(
                "timezone",
                WARNING,
                f"the bundle's timezone {name} was inferred from waypoint positions",
                f"Confirm it by setting smart.timezone: {name} in sync.yaml (or "
                f"--timezone {name}); "
                "if it is wrong, re-export with SMART_ABLE_TIMEZONE set.",
            )
        ]
    return []


def check_language(ctx: PreflightContext) -> list:
    b = ctx.bundle
    lang = next((x for x in b.manifest.languages if x["code"] == b.language), None)
    if not lang or not lang.get("missing"):
        return []
    return [
        Finding(
            "language",
            WARNING,
            f"{lang['missing']} element(s) have no label in {b.language!r}; "
            f"they fall back to {b.manifest.default_language!r} or any language with "
            "one",
            "Pick the best-covered language in smart-able's Data Model tab and pass it "
            "as --smart-language.",
            count=int(lang["missing"]),
        )
    ]


def check_observers(ctx: PreflightContext) -> list:
    """An event's `reported_by` is the observer's subject on the site, else the
    leg leader's or first member's: the importer's own rule, against the
    subjects the site has. An observation with none of those stays unreported."""
    with_subject = set(subjects_by_member(ctx))
    bad, affected = [], set()
    for p in ctx.bundle.patrols:
        for leg in p["legs"]:
            covered = any(
                m.get("employee_uuid") in with_subject for m in leg.get("members") or []
            )
            if covered:
                continue
            for w in leg["waypoints"]:
                for g in w["observation_groups"]:
                    for o in g["observations"]:
                        if o.get("employee_uuid") not in with_subject:
                            bad.append(f"{p.get('id')}: observation {o['uuid']}")
                            affected.add(p["uuid"])
    # an independent incident has no leg: only its own observer can report it
    for w in ctx.bundle.incidents:
        for g in w["observation_groups"]:
            for o in g["observations"]:
                if o.get("employee_uuid") not in with_subject:
                    bad.append(f"incident {w.get('id')}: observation {o['uuid']}")
    if not bad:
        return []
    return [
        Finding.of(
            "observers",
            WARNING,
            f"{len(bad)} observation(s) have no observer with a subject and no patrol "
            "member to stand in; their events will carry no reported-by",
            "Nothing to do unless it matters: give the observer an employee record in "
            "SMART and re-export, or accept events without a reporter.",
            bad,
            affected=affected,
        )
    ]


def check_bundle_warnings(ctx: PreflightContext) -> list:
    warnings = list(ctx.bundle.manifest.warnings or [])
    if not warnings:
        return []
    return [
        Finding.of(
            "bundle_warnings",
            WARNING,
            f"smart-able recorded {len(warnings)} warning(s) when it wrote the bundle",
            "Read them in the bundle's manifest.json; smart-able's quirks.html "
            "explains each kind.",
            warnings,
        )
    ]


ALL_CHECKS: list = [
    check_leg_span,
    check_time_coverage,
    check_timezone,
    check_language,
    check_bundle_warnings,
]


def run_preflight(
    api,
    bundle: Bundle,
    *,
    timezone=None,
    event_type_prefix=None,
    event_type_version="v2",
    checks=None,
    event_type_sets=None,
    skip_models=(),
) -> PreflightReport:
    if event_type_sets and event_type_prefix:
        raise ValueError(
            "give event_type_sets or event_type_prefix, not both: a set names "
            "its own prefix"
        )
    ctx = PreflightContext(
        api=api,
        bundle=bundle,
        timezone=timezone,
        event_type_prefix=event_type_prefix,
        event_type_version=event_type_version,
        event_type_sets=tuple(event_type_sets or ()),
        skip_models=tuple(skip_models or ()),
    )
    findings: list = []
    for check in checks if checks is not None else ALL_CHECKS:
        try:
            findings.extend(check(ctx))
        except Exception as e:  # one check's failure must not hide the others
            logger.exception("preflight check %s failed", check.__name__)
            findings.append(
                Finding(
                    "check_failed",
                    BLOCKING,
                    f"{check.__name__} could not run: {type(e).__name__}: {e}",
                    "Fix the cause (often access or connectivity) and run "
                    "patrol-preflight again.",
                )
            )
    # A blocking finding that names no patrols (a timezone mismatch, a check
    # that could not run) blocks the whole site, so it blocks every patrol.
    everyone = sorted(p["uuid"] for p in bundle.patrols)
    for f in findings:
        if f.level == BLOCKING and not f.affected_patrols:
            f.affected_patrols = everyone
    findings.sort(key=lambda f: (f.level != BLOCKING,))
    ca = bundle.manifest.conservation_area
    return PreflightReport(
        event_types_map=dict(ctx.cache.get("event_types_map") or {}),
        polygon_event_types=set(ctx.cache.get("polygon_event_types") or ()),
        event_type_variants=dict(ctx.cache.get("event_type_variants") or {}),
        event_type_routes=dict(ctx.cache.get("event_type_routes") or {}),
        routing=dict(ctx.cache.get("routing") or {}),
        findings=findings,
        context={
            "conservation_area": {
                "id": ca.get("id"),
                "name": ca.get("name"),
                "uuid": ca.get("uuid"),
            },
            "patrols": len(bundle.patrols),
            "incidents": len(bundle.incidents),
            "language": bundle.language,
            "timezone": bundle.manifest.timezone,
        },
    )


# ── site checks ─────────────────────────────────────────────────

# What das enforces, as user/me reports it: the patrol endpoints and the patrol
# configuration need activity.*_patrol; linking an event to a segment needs
# eventrelatedsegments. Creating an event is checked per event category
# (activity.<category>_create, shown as "<category>": ["add"]); see
# check_permissions.
REQUIRED_PERMISSIONS = {
    "patrol": ("add", "change", "view"),
    "eventrelatedsegments": ("add",),
}


def flag_on(ctx: PreflightContext) -> bool:
    return bool(ctx.once("flag", ctx.api.patrol_schemas_enabled))


def check_feature_flag(ctx: PreflightContext) -> list:
    if flag_on(ctx):
        return []
    return [
        Finding.of(
            "feature_flag",
            BLOCKING,
            "the patrol_schemas preview feature is off on this site, so it has no "
            "patrol "
            "legs, "
            "universal patrol fields, teams or rosters to import into",
            "Django admin > Preview features > patrol_schemas > enable it for this "
            "tenant "
            "(ask ER Core if the page is not available), then run patrol-datamodel and "
            "patrol-preflight again.",
            affected=[p["uuid"] for p in ctx.bundle.patrols],
        )
    ]


def check_permissions(ctx: PreflightContext) -> list:
    me = ctx.once("me", ctx.api.get_me)
    if me.get("is_superuser"):
        return []
    have = me.get("permissions") or {}
    missing = [
        f"{model}: {action}"
        for model, actions in REQUIRED_PERMISSIONS.items()
        for action in actions
        if action not in (have.get(model) or [])
    ]
    # A global permission blocks every patrol; an event category's only the
    # patrols with observations that resolve to its event types.
    affected = {p["uuid"] for p in ctx.bundle.patrols} if missing else set()
    for cat, patrols in sorted(_event_categories(ctx).items()):
        if "add" not in (have.get(cat) or []):
            missing.append(f"{cat}: add (event category)")
            affected |= patrols
    if not missing:
        return []
    return [
        Finding.of(
            "permissions",
            BLOCKING,
            f"the operator lacks {len(missing)} permission(s) the import needs",
            "Django admin > Users > the operator: grant each permission listed (app "
            "`activity`; an event category's add is its <category>_create "
            "permission, usually granted through a permission set).",
            missing,
            affected=affected,
        )
    ]


def check_patrol_types(ctx: PreflightContext) -> list:
    if not flag_on(ctx):
        return []
    by_transport = {p.transport_uuid: p for p in build_patrol_types(ctx.bundle)}
    problems, affected = {}, set()
    for p in ctx.bundle.patrols:
        for leg in p["legs"]:
            plan = by_transport.get(leg.get("transport_uuid"))
            if plan is None:
                continue
            if plan.value not in problems:
                existing = ctx.api.get_patrol_type(plan.value)
                problems[plan.value] = (
                    "missing"
                    if existing is None
                    else "inactive"
                    if not existing.get("is_active", True)
                    else None
                )
            if problems[plan.value]:
                affected.add(p["uuid"])
    bad = [f"{value} ({why})" for value, why in sorted(problems.items()) if why]
    if not bad:
        return []
    return [
        Finding.of(
            "patrol_types",
            BLOCKING,
            f"{len(bad)} patrol type(s) the legs need are missing or inactive",
            "Run patrol-datamodel; activate an inactive type in EarthRanger admin > "
            "Patrol "
            "types.",
            bad,
            affected=affected,
        )
    ]


def check_segment_schema(ctx: PreflightContext) -> list:
    if not flag_on(ctx):
        return []
    site = (ctx.api.get_segment_schema() or {}).get("json", {}).get("properties", {})
    ours = build_segment_schema(ctx.bundle)["json"]["properties"]
    bad = []
    for name in ours:
        if name not in site:
            bad.append(f"{name} (missing)")
        elif site[name].get("deprecated"):
            bad.append(f"{name} (deprecated)")
    if not bad:
        return []
    return [
        Finding.of(
            "segment_schema",
            BLOCKING,
            f"{len(bad)} universal patrol field(s) are missing or deprecated on the "
            "site",
            "Run patrol-datamodel; if an admin deprecated a field on purpose, restore "
            "it "
            "in the patrol form builder.",
            bad,
            affected=[p["uuid"] for p in ctx.bundle.patrols],
        )
    ]


def _choice_records(ctx: PreflightContext, field: str) -> list:
    return ctx.once(
        f"choices:{field}", lambda: _fetch_existing(er_client=ctx.api.er, field=field)
    )


def _used_choices(bundle: Bundle) -> dict:
    """field -> {value: set of patrol uuids} for every option a patrol uses."""
    ref = bundle.reference
    by_uuid = {x.uuid: x for x in ref.mandates + ref.stations if x.uuid}
    used: dict = {}

    def add(field, value, patrol):
        if value:
            used.setdefault(field, {}).setdefault(value, set()).add(patrol)

    attrs = {a.uuid: a for a in ref.patrol_attributes}
    for p in bundle.patrols:
        if p.get("station_uuid") in by_uuid:
            add(
                CHOICE_FIELD_STATION,
                choice_value(by_uuid[p["station_uuid"]]),
                p["uuid"],
            )
        if p.get("patrol_type"):
            add(CHOICE_FIELD_CLASS, p["patrol_type"].lower(), p["uuid"])
        for leg in p["legs"]:
            if leg.get("mandate_uuid") in by_uuid:
                add(
                    CHOICE_FIELD_MANDATE,
                    choice_value(by_uuid[leg["mandate_uuid"]]),
                    p["uuid"],
                )
        for a in p.get("attributes") or []:
            attr = attrs.get(a.get("attribute_uuid"))
            if attr and attr.type.strip() in ("LIST", "MLIST", "TREE"):
                values = (
                    a["value"] if isinstance(a.get("value"), list) else [a.get("value")]
                )
                for v in values:
                    opt = next((o for o in attr.options if o.key == v), None)
                    add(
                        custom_choice_field(attr.key),
                        choice_value(opt) if opt else None,
                        p["uuid"],
                    )
    return used


def check_choices(ctx: PreflightContext) -> list:
    if not flag_on(ctx):
        return []
    bad, affected = [], set()
    for field_name, values in sorted(_used_choices(ctx.bundle).items()):
        records = {r["value"]: r for r in _choice_records(ctx, field_name)}
        for value, patrols in sorted(values.items()):
            r = records.get(value)
            if r is None or not r.get("is_active", True):
                bad.append(
                    f"{field_name}: {value} ({'missing' if r is None else 'inactive'})"
                )
                affected |= patrols
    if not bad:
        return []
    return [
        Finding.of(
            "choices",
            WARNING,
            f"{len(bad)} option(s) the patrols use are missing or inactive; those "
            "fields "
            "would be stored "
            "without a matching dropdown entry",
            "Run patrol-datamodel; re-activate an option an admin switched off in "
            "Django "
            "admin > Choices.",
            bad,
            affected=affected,
        )
    ]


ALL_CHECKS = [
    check_feature_flag,
    check_permissions,
    check_patrol_types,
    check_segment_schema,
    check_choices,
    check_leg_span,
    check_time_coverage,
    check_timezone,
    check_language,
    check_bundle_warnings,
]


def subjects_by_member(ctx: PreflightContext) -> dict:
    def build():
        out = {}
        for s in ctx.api.list_subjects():
            mid = (s.get("additional") or {}).get("smart_member_id")
            if mid:
                out[str(mid)] = s
        return out

    return ctx.once("subjects", build)


def _member_patrols(bundle: Bundle) -> dict:
    out: dict = {}
    for p in bundle.patrols:
        for leg in p["legs"]:
            for m in leg["members"]:
                out.setdefault(m["employee_uuid"], set()).add(p["uuid"])
    return out


def _resolved(ctx):
    return ctx.once("resolved", ctx.api.get_patrol_config_resolved) or {}


def check_subjects(ctx: PreflightContext) -> list:
    if not flag_on(ctx):
        return []
    subjects = subjects_by_member(ctx)
    on_roster = {m["id"] for m in _resolved(ctx).get("members") or []}
    bad, affected = [], set()
    for member, patrols in sorted(_member_patrols(ctx.bundle).items()):
        s = subjects.get(member)
        if s is None:
            bad.append(f"{member}: no subject with this smart_member_id")
        elif s.get("is_active", True) and s["id"] not in on_roster:
            bad.append(
                f"{s['id']} ({s.get('name')}): active but not on the patrol member "
                "roster"
            )
        else:
            continue
        affected |= patrols
    if not bad:
        return []
    return [
        Finding.of(
            "subjects",
            BLOCKING,
            f"{len(bad)} patrol member(s) cannot be put on a segment",
            "Run patrol-datamodel (it creates the subjects and, with --roster-group, "
            "adds "
            "them to the roster); "
            "otherwise add them in Django admin > Subject groups to a group listed "
            "under "
            "Patrol configuration > members.",
            bad,
            affected=affected,
        )
    ]


def check_inactive_members(ctx: PreflightContext) -> list:
    if not flag_on(ctx):
        return []
    subjects = subjects_by_member(ctx)
    configured = [
        g["id"]
        for g in (ctx.once("config", ctx.api.get_patrol_config) or {}).get("members")
        or []
    ]
    in_groups = (
        set().union(*[ctx.api.group_subject_ids(g) for g in configured])
        if configured
        else set()
    )
    retired, stranded, affected, stranded_affected = [], [], set(), set()
    for member, patrols in sorted(_member_patrols(ctx.bundle).items()):
        s = subjects.get(member)
        if s is None or s.get("is_active", True):
            continue
        label = f"{s['id']} ({s.get('name')})"
        retired.append(label)
        affected |= patrols
        if s["id"] not in in_groups:
            stranded.append(label)
            stranded_affected |= patrols
    out = []
    if retired:
        out.append(
            Finding.of(
                "inactive_members",
                WARNING,
                f"{len(retired)} patrol member(s) are retired (inactive subjects)",
                "Nothing to do: das accepts only active members on a segment, so "
                "import-patrols reactivates "
                "these subjects for the run and retires them again when it finishes "
                "(recorded in its ledger).",
                retired,
                affected=affected,
            )
        )
    if stranded:
        out.append(
            Finding.of(
                "inactive_members",
                BLOCKING,
                f"{len(stranded)} retired member(s) are in no configured member group, "
                "so "
                "reactivating them "
                "would still leave them off the roster",
                "Add them to a group listed under Patrol configuration > members "
                "(Django "
                "admin > Subject groups).",
                stranded,
                affected=stranded_affected,
            )
        )
    return out


def check_teams(ctx: PreflightContext) -> list:
    if not flag_on(ctx):
        return []
    # The configuration lists every team with is_active; /resolved drops the
    # inactive ones, which would report them as missing.
    teams = (ctx.once("config", ctx.api.get_patrol_config) or {}).get("teams") or []
    names = {}
    for t in teams:
        for k in ("display", "value"):
            if t.get(k):
                names[t[k].strip().lower()] = t
    team_patrols: dict = {}
    for p in ctx.bundle.patrols:
        if p.get("team_uuid"):
            team_patrols.setdefault(p["team_uuid"], set()).add(p["uuid"])
    bad, affected = [], set()
    for req in build_team_requirements(ctx.bundle):
        t = names.get(req.name.strip().lower())
        if t is None or not t.get("is_active", True):
            bad.append(
                f"{req.name} ({'missing' if t is None else 'inactive'}, "
                f"{req.referenced_by_patrols} patrols)"
            )
            affected |= team_patrols.get(req.uuid, set())
    if not bad:
        return []
    return [
        Finding.of(
            "teams",
            BLOCKING,
            f"{len(bad)} patrol team(s) are missing or inactive",
            "Django admin > Patrol configuration > Teams: add (or activate) a team "
            "whose "
            "display is the name shown; "
            "patrol-datamodel's checklist lists their SMART members.",
            bad,
            affected=affected,
        )
    ]


ALL_CHECKS = [
    check_feature_flag,
    check_permissions,
    check_patrol_types,
    check_segment_schema,
    check_choices,
    check_subjects,
    check_inactive_members,
    check_teams,
    check_leg_span,
    check_time_coverage,
    check_timezone,
    check_language,
    check_bundle_warnings,
]


def category_path(hkey: str) -> str:
    """The part of an event-type value that names the SMART category: the
    hkey without its trailing dot, dots as underscores, lower-case (the rule
    in choices.event_type_value_for)."""
    return hkey.strip(".").replace(".", "_").lower()


def _observed_categories(bundle: Bundle) -> dict:
    out: dict = {}
    for p in bundle.patrols:
        for leg in p["legs"]:
            for w in leg["waypoints"]:
                for g in w["observation_groups"]:
                    for o in g["observations"]:
                        if o.get("category_hkey"):
                            out.setdefault(o["category_hkey"], set()).add(p["uuid"])
    # a category only independent incidents use is observed too; it names no patrol
    for w in bundle.incidents:
        for g in w["observation_groups"]:
            for o in g["observations"]:
                if o.get("category_hkey"):
                    out.setdefault(o["category_hkey"], set())
    return out


_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# The prefixes the data model sync writes: smart-ca-import (--from-file) or the
# CA uuid (Connect), optionally followed by a configurable model uuid.
_KNOWN_PREFIX = rf"(?:smart-ca-import|{_UUID})(?:_{_UUID})?"


def resolve_event_types(bundle: Bundle, event_types: list, prefix: str | None):
    """Map each observed category hkey to one event type, preferring active
    ones; an inactive match is used when no active one exists (datamodel
    --bundle creates those for parent or retired categories, and das accepts
    events against them).

    Returns (chosen, ambiguous, unmatched, variants): chosen {hkey: value};
    ambiguous {hkey: [values]}; unmatched [hkey]; variants {hkey: [values]}
    for categories present only as split-mode configurable model variants.
    Only the value shapes the data model sync writes are accepted, so a
    longer path that happens to end the same way is never picked.
    """
    active = [
        e["value"].lower()
        for e in event_types
        if e.get("value") and e.get("is_active", True)
    ]
    inactive = [
        e["value"].lower()
        for e in event_types
        if e.get("value") and not e.get("is_active", True)
    ]
    displays = _displays(event_types)
    head = re.escape(prefix.lower()) if prefix else _KNOWN_PREFIX
    chosen, ambiguous, unmatched, variants = {}, {}, [], {}
    for hkey in sorted(_observed_categories(bundle)):
        path = re.escape(category_path(hkey))
        exact = re.compile(rf"^{head}_{path}$")
        candidates = sorted(v for v in active if exact.match(v)) or sorted(
            v for v in inactive if exact.match(v)
        )
        if len(candidates) == 1:
            chosen[hkey] = candidates[0]
        elif candidates:
            ambiguous[hkey] = candidates
        else:
            # a variant of a category below this one has the same shape: left out
            split = sorted(
                v
                for v in active
                if variant_head(hkey, v, displays.get(v), prefix) is not _BELOW
            )
            if split:
                variants[hkey] = split
            else:
                unmatched.append(hkey)
    return chosen, ambiguous, unmatched, variants


def _displays(event_types: list) -> dict:
    return {e["value"].lower(): e.get("display") for e in event_types if e.get("value")}


_BELOW = object()


def variant_head(hkey: str, value: str, display, prefix: str | None):
    """What a variant event type's value begins with, up to the form's name
    (<prefix>_<category path>), when the value is a variant of this category.

    A value reads <prefix>_<category path>_<form slug>_<8 hex>, and both the
    path and the slug hold underscores, so the value alone does not say where
    one ends: animals_bushmeat_ranger_form is the form "Bushmeat ranger form"
    of animals, or the form "Ranger form" of animals.bushmeat. The event
    type's display is the form's name, and settles it.

    Returns the head when the display confirms the value is this category's;
    _BELOW when the value is not a variant of it, or is one of a category
    below it; None when the display does not say (it was renamed on the site).
    """
    head = re.escape(prefix.lower()) if prefix else _KNOWN_PREFIX
    path = re.escape(category_path(hkey))
    m = re.match(rf"^({head}_{path})_(.+)_[0-9a-f]{{8}}$", value.lower())
    if not m:
        return _BELOW
    slug = sanitize_choice_value(display) if isinstance(display, str) else ""
    if m.group(2) == slug:
        return m.group(1)
    if slug and m.group(2).endswith("_" + slug):
        return _BELOW
    return None


# What of a field's definition says what an event may hold in it. Its title
# and description are how a form words it, and `deprecated` is whether a form
# shows it: two forms of one category differ in those and hold the same data.
_FIELD_WORDING = ("title", "description", "deprecated")


def _fields(schema) -> dict | None:
    props = schema.get("properties") if isinstance(schema, dict) else None
    return props if isinstance(props, dict) else None


def _holds(definition) -> str:
    kept = (
        {k: v for k, v in definition.items() if k not in _FIELD_WORDING}
        if isinstance(definition, dict)
        else definition
    )
    return json.dumps(kept, sort_keys=True)


def _shown(fields: dict) -> set:
    return {
        k
        for k, d in fields.items()
        if not (isinstance(d, dict) and d.get("deprecated"))
    }


def widest_variant(schemas: dict, head: str, polygon=frozenset()) -> str | None:
    """Of a category's variant event types, the one that can take any of the
    category's observations with every value shown, or None when there is
    none. `schemas` is {event type value: its JSON schema}; `head` is what the
    values begin with, up to the form's name (<prefix>_<category path>);
    `polygon` holds the values that are polygon event types.

    SMART does not record which form an observation was made on. The variants
    are comparable when each field two of them share holds the same thing in
    both: the same type and the same choice list. Among comparable variants
    the widest has every field any of them has, and shows every field any of
    them shows. A polygon is not a field of the schema: it is the event's
    geometry, and only a polygon event type takes one. So when any variant is
    a polygon type, the widest is one too. When several are equally wide, the
    one whose form is named as the category is taken, else the first by
    value."""
    fields = {v: _fields(s) for v, s in schemas.items()}
    if not fields or any(f is None for f in fields.values()):
        return None
    held: dict = {}
    for f in fields.values():
        for key, definition in f.items():
            if held.setdefault(key, _holds(definition)) != _holds(definition):
                return None  # not comparable
    shown = set().union(*[_shown(f) for f in fields.values()])
    widest = sorted(
        v
        for v, f in fields.items()
        if set(f) == set(held)
        and _shown(f) >= shown
        and (v in polygon or not polygon & set(fields))
    )
    if not widest:
        return None
    category = head.rsplit("_", 1)[-1]
    for v in widest:
        form = v[len(head) + 1 :].rsplit("_", 1)[0] if v.startswith(head + "_") else ""
        if form.replace("_", "") == category:
            return v
    return widest[0]


def _event_categories(ctx: PreflightContext) -> dict:
    """ER event category -> the patrols with an observation whose event type
    it holds. A category that only independent incidents write to is there
    too, with no patrol."""
    ets = ctx.once(
        "event_types", lambda: ctx.api.list_event_types(ctx.event_type_version)
    )
    values: dict = {}  # event type value -> the patrols that write to it
    if ctx.event_type_sets:
        # several sets: only the event types the routes write to, each with
        # the patrols whose own observations take that route. A type a set
        # holds and no observation goes to asks for nothing.
        _, _, routes = _routes(ctx, ets)
        users = _pair_patrols(ctx.bundle)
        for pair, r in routes.items():
            if not r.left_out:
                values.setdefault(r.value, set()).update(users.get(pair, set()))
    else:
        used = _observed_categories(ctx.bundle)
        chosen, ambiguous, _, variants = resolve_event_types(
            ctx.bundle, ets, ctx.event_type_prefix
        )
        for h, v in chosen.items():
            values.setdefault(v, set()).update(used.get(h, set()))
        # a category the prefix cannot settle: every type it might be
        for h, vs in list(ambiguous.items()) + list(variants.items()):
            for v in vs:
                values.setdefault(v, set()).update(used.get(h, set()))
    out: dict = {}
    for e in ets:
        value = (e.get("value") or "").lower()
        cat = e.get("category")
        cat = cat.get("value") if isinstance(cat, dict) else cat
        if value in values and cat:
            out.setdefault(cat, set()).update(values[value])
    return out


def _pair_patrols(bundle: Bundle) -> dict:
    """(waypoint's configurable model or None, category hkey) -> the patrols
    with such an observation. A pair only independent incidents have is there
    too; it names no patrol."""
    out: dict = {}

    def add(w, patrol):
        model = norm_model(w.get("configurable_model_uuid"))
        for g in w["observation_groups"]:
            for o in g["observations"]:
                if o.get("category_hkey"):
                    at = out.setdefault((model, o["category_hkey"]), set())
                    if patrol:
                        at.add(patrol)

    for p in bundle.patrols:
        for leg in p["legs"]:
            for w in leg["waypoints"]:
                add(w, p["uuid"])
    for w in bundle.incidents:
        add(w, None)
    return out


def _resolve_set(ctx: PreflightContext, ets: list, prefix, polygon_values: set):
    """One set's event type for each observed category: resolve_event_types,
    then the widest variant for a category that has one event type per form.

    Returns (chosen, ambiguous, unmatched, variants, widened); widened is
    {hkey: its variant types} for the categories chosen among variants."""
    chosen, ambiguous, unmatched, variants = resolve_event_types(
        ctx.bundle, ets, prefix
    )
    displays = _displays(ets)
    widened: dict = {}
    for hkey, values in sorted(variants.items()):
        heads = {variant_head(hkey, v, displays.get(v), prefix) for v in values}
        if len(heads) != 1 or None in heads:
            continue  # a display does not confirm the form: not ours to choose
        schemas = {
            v: ctx.once(
                f"event_type_schema:{v}",
                lambda v=v: ctx.api.event_type_schema(v, ctx.event_type_version),
            )
            for v in values
        }
        target = widest_variant(schemas, heads.pop(), polygon_values)
        if target:
            chosen[hkey] = target
            widened[hkey] = list(values)
    variants = {h: v for h, v in variants.items() if h not in widened}
    return chosen, ambiguous, unmatched, variants, widened


def _polygon_values(ets: list) -> set:
    return {
        e["value"].lower()
        for e in ets
        if e.get("value") and e.get("geometry_type") == POLYGON_GEOMETRY
    }


def _routes(ctx: PreflightContext, ets: list) -> tuple:
    """Several event type sets: (each set resolved, the observed pairs, the
    route of each pair). Worked out once for the checks that need it."""

    def work():
        polygon = _polygon_values(ets)
        sets = ctx.event_type_sets
        per_set = [_resolve_set(ctx, ets, s.prefix, polygon) for s in sets]
        pairs = _observed_pairs(ctx.bundle)
        # A configurable model's set has a category when it holds an active
        # event type for it. A push of that model with history creates
        # inactive types for the observed categories outside the model; those
        # are not the model's, and must not take observations from the base
        # data model's set. The base set's inactive types (parents, retired
        # categories) do hold their history.
        inactive = {
            e["value"].lower()
            for e in ets
            if e.get("value") and e.get("is_active") is False
        }
        has = [
            r[0]
            if s.model is None
            else {h: v for h, v in r[0].items() if v not in inactive}
            for s, r in zip(sets, per_set, strict=True)
        ]
        return per_set, pairs, route(pairs, sets, has, ctx.skip_models)

    return ctx.once("routes", work)


def _observed_pairs(bundle: Bundle) -> dict:
    """(waypoint's configurable model or None, category hkey) -> how many
    observations. A bundle written before waypoints named their model has
    none: every pair's model is None."""
    out: dict = {}
    for w in bundle.waypoints():
        model = norm_model(w.get("configurable_model_uuid"))
        for g in w["observation_groups"]:
            for o in g["observations"]:
                if o.get("category_hkey"):
                    key = (model, o["category_hkey"])
                    out[key] = out.get(key, 0) + 1
    return out


def _routing_summary(sets, pairs: dict, routes: dict) -> dict:
    loaded = {norm_model(s.model) for s in sets}
    rows = [
        {"model": s.model, "prefix": s.prefix, **{r: 0 for r in RULES}, LEFT_OUT: 0}
        for s in sets
    ]
    unloaded: dict = {}
    skipped: dict = {}
    without = left_out = 0
    for (model, hkey), n in pairs.items():
        r = routes.get((model, hkey))
        if r is None:
            without += n
        elif r.left_out:
            left_out += n
            if r.set_index < 0:  # its model is skipped
                skipped[model] = skipped.get(model, 0) + n
                continue
            rows[r.set_index][LEFT_OUT] += n
        else:
            rows[r.set_index][r.rule] += n
        if model is not None and model not in loaded:
            u = unloaded.setdefault(
                model,
                {"model": model, "observations": 0, CATEGORY: 0, BASE: 0}
                | {"without_route": 0, LEFT_OUT: 0},
            )
            u["observations"] += n
            u[r.rule if r else "without_route"] += n
    return {
        "sets": rows,
        "without_route": without,
        LEFT_OUT: left_out,
        "left_out_models": [
            {"model": m, "observations": skipped[m]} for m in sorted(skipped)
        ],
        "unloaded_models": [unloaded[m] for m in sorted(unloaded)],
    }


def check_event_types(ctx: PreflightContext) -> list:
    ets = ctx.once(
        "event_types", lambda: ctx.api.list_event_types(ctx.event_type_version)
    )
    polygon_values = _polygon_values(ets)
    used = _observed_categories(ctx.bundle)
    out = []
    sets = ctx.event_type_sets
    if sets:
        # several sets of event types: each observation goes to the set of the
        # model it belongs to (event_type_routes)
        per_set, pairs, routes = _routes(ctx, ets)
        summary = _routing_summary(sets, pairs, routes)
        ctx.cache["event_type_routes"] = routes
        ctx.cache["routing"] = summary
        ctx.cache["event_types_map"] = {}
        # (category, event type) for every route in use
        chosen_pairs = sorted(
            {(h, r.value) for (_, h), r in routes.items() if not r.left_out}
        )
        widened_pairs = {
            (h, r.value): per_set[r.set_index][4][h]
            for (_, h), r in routes.items()
            if not r.left_out and h in per_set[r.set_index][4]
        }
        ctx.cache["event_type_variants"] = {
            v: list(values) for (_, v), values in widened_pairs.items()
        }
        without = {h for (m, h) in pairs if (m, h) not in routes}
        base = next(
            (r for s, r in zip(sets, per_set, strict=True) if s.model is None), None
        )
        # with a base data model, a category still without a route is one the
        # base set lacks: the findings a single set gives. Without one, the
        # observations are left out and the import goes on.
        ambiguous = {h: v for h, v in (base[1] if base else {}).items() if h in without}
        unmatched = [h for h in (base[2] if base else []) if h in without]
        variants = {h: v for h, v in (base[3] if base else {}).items() if h in without}
        if without and not base:
            counts = {
                h: sum(
                    n for (m, c), n in pairs.items() if c == h and (m, c) not in routes
                )
                for h in without
            }
            out.append(
                Finding.of(
                    "observations_without_route",
                    WARNING,
                    f"{sum(counts.values())} observation(s) have no event type "
                    "among the event type sets given, and the base data model is "
                    "not one of them",
                    "They are left out of the import. An observation goes to the "
                    "set of the configurable model its waypoint names, else to "
                    "the only configurable model's set that has its category, "
                    "else to the base data model's set. To import these, push "
                    "the base data model and add its set (--event-type-set "
                    "<prefix>).",
                    [f"{h}: {n}" for h, n in sorted(counts.items())],
                    affected=set().union(*[used.get(h, set()) for h in without]),
                )
            )
        if summary["unloaded_models"]:
            out.append(
                Finding.of(
                    "observations_of_unloaded_model",
                    WARNING,
                    f"{sum(u['observations'] for u in summary['unloaded_models'])} "
                    "observation(s) were recorded with a configurable model that "
                    "is not among the event type sets given",
                    "Nothing to do if that is intended: each goes to the only "
                    "configurable model's set that has its category, else to the "
                    "base data model's set. To record them against their own "
                    "model, push that model and add its set (--event-type-set "
                    "<cm uuid>=<prefix>).",
                    [
                        f"{u['model']}: {u['observations']} observation(s) "
                        f"({u[CATEGORY]} by category, {u[BASE]} to the base data "
                        f"model, {u['without_route']} without an event type)"
                        for u in summary["unloaded_models"]
                    ],
                )
            )

        def etype_of(w, o):
            r = routes.get(
                (norm_model(w.get("configurable_model_uuid")), o["category_hkey"])
            )
            return r.value if r else None
    else:
        chosen, ambiguous, unmatched, variants, widened = _resolve_set(
            ctx, ets, ctx.event_type_prefix, polygon_values
        )
        ctx.cache["event_types_map"] = chosen
        ctx.cache["event_type_variants"] = widened
        chosen_pairs = sorted(chosen.items())
        widened_pairs = {(h, chosen[h]): v for h, v in widened.items()}

        def etype_of(w, o):
            return chosen.get(o["category_hkey"])

    polygon_types = {v for _, v in chosen_pairs if v.lower() in polygon_values}
    ctx.cache["polygon_event_types"] = polygon_types
    # (category, its event type) -> the observations that recorded a polygon;
    # and, where the type is a polygon type, those that did not, by reason
    drawn: dict = {}
    fallbacks: dict = {}
    for w in ctx.bundle.waypoints():
        for g in w["observation_groups"]:
            for o in g["observations"]:
                h = o.get("category_hkey")
                if not h:
                    continue
                key = (h, etype_of(w, o))
                if has_polygon(o):
                    drawn[key] = drawn.get(key, 0) + 1
                elif key[1] in polygon_types:
                    by_reason = fallbacks.setdefault(key, {})
                    reason = synthetic_reason(o)
                    by_reason[reason] = by_reason.get(reason, 0) + 1
    if fallbacks:
        total = sum(n for r in fallbacks.values() for n in r.values())
        bad = sum(r.get(NOT_A_POLYGON, 0) for r in fallbacks.values())

        def line(key):
            r = fallbacks[key]
            parts = [f"{sum(r.values()) - r.get(NOT_A_POLYGON, 0)} with a point only"]
            if r.get(NOT_A_POLYGON):
                parts.append(f"{r[NOT_A_POLYGON]} whose SMART shape was not a polygon")
            return f"{key[0]}: {key[1]} ({', '.join(parts)})"

        out.append(
            Finding.of(
                "event_types",
                WARNING,
                f"{total} observation(s) of a polygon event type have no polygon "
                "to import"
                + (
                    f" ({bad} of them because the SMART shape was not a polygon: "
                    "fewer than three distinct points)"
                    if bad
                    else ""
                ),
                "Nothing to do. An event of a polygon type cannot take a point, "
                "so each of these gets a small triangle drawn around its "
                "waypoint (10 m from the centre to each corner), marked "
                "smart_synthetic in the geometry's properties. The event's "
                "details keep the waypoint's position and the reason. An "
                "observation with no position either is imported with no "
                "geometry.",
                [line(key) for key in sorted(fallbacks)],
                affected=set().union(*[used.get(h, set()) for h, _ in fallbacks]),
            )
        )
    left_out = {
        key: n for key, n in drawn.items() if key[1] and key[1] not in polygon_types
    }
    if left_out:
        out.append(
            Finding.of(
                "event_types",
                WARNING,
                f"{sum(left_out.values())} observation(s) recorded a polygon, but "
                "their event type on the site is a point type",
                "Their events import at the waypoint's position and the polygon "
                "is left out: EarthRanger refuses a geometry on an event of a "
                "point type. To keep the polygons, make the event type a "
                "polygon type before importing: re-run datamodel so that it "
                "updates the event types (it creates the type as a polygon "
                "type on a site that does not have it yet).",
                [f"{h}: {v} ({n})" for (h, v), n in sorted(left_out.items())],
                affected=set().union(*[used.get(h, set()) for h, _ in left_out]),
            )
        )
    if unmatched:
        out.append(
            Finding.of(
                "event_types",
                BLOCKING,
                f"{len(unmatched)} observed SMART categor(ies) have no active event "
                "type "
                "on the site",
                "Each has one of these causes. (1) The data model was not pushed: "
                "er-smart-sync datamodel --from-file <ca>/datamodel.xml "
                "[--cm-from-file <ca>/configurable_model_<uuid>.xml] --ca-identifier "
                "<ID>. (2) It is a parent category, or one that is inactive in "
                "SMART: the sync skips those unless given the bundle, so re-run "
                "datamodel with --bundle <bundle dir> to create them inactive. "
                "(3) The "
                "operator lacks the category permission to read its event types: "
                "non-superusers only see event types of categories they can read. "
                "With --event-type-prefix set, also check it is the prefix that push "
                "used.",
                unmatched,
                affected=set().union(*[used[h] for h in unmatched]),
            )
        )
    if ambiguous:
        out.append(
            Finding.of(
                "event_types",
                BLOCKING,
                f"{len(ambiguous)} categor(ies) match more than one event type "
                "(several "
                "data model pushes on this site)",
                "Pass --event-type-prefix with the prefix of the push to import "
                "against: "
                "smart-ca-import for "
                "--from-file, smart-ca-import_<cm uuid> with a configurable model, or "
                "the "
                "SMART CA uuid for Connect.",
                [f"{h}: {', '.join(c)}" for h, c in sorted(ambiguous.items())],
                affected=set().union(*[used[h] for h in ambiguous]),
            )
        )
    inactive = {
        e["value"].lower()
        for e in ets
        if e.get("value") and not e.get("is_active", True)
    }
    retired = [(h, v) for h, v in chosen_pairs if v in inactive]
    if retired:
        out.append(
            Finding.of(
                "event_types",
                WARNING,
                f"{len(retired)} observed categor(ies) map to an inactive event "
                "type (a SMART parent or retired category)",
                "Nothing to do: their events import against the inactive type, "
                "which ER does not offer for new reports. Activate the type in "
                "EarthRanger admin > Event types if rangers should keep using it.",
                [f"{h}: {v}" for h, v in retired],
                affected=set().union(*[used[h] for h, _ in retired]),
            )
        )
    if widened_pairs:
        out.append(
            Finding.of(
                "event_types",
                WARNING,
                f"{len(widened_pairs)} observed categor(ies) have one event type per "
                "form of the configurable model; their observations go to the "
                "widest one",
                "Nothing to do. SMART does not record which form an observation "
                "was made on. The forms hold the same fields with the same "
                "choices, and one of them shows every field that any of them "
                "shows: each observation is imported as an event of that type, "
                "so no value is hidden. The event's details list the types it "
                "was chosen from (smart_.event_type_chosen_from).",
                [
                    f"{h}: {value} (chosen from {', '.join(v)})"
                    for (h, value), v in sorted(widened_pairs.items())
                ],
                affected=set().union(*[used[h] for h, _ in widened_pairs]),
            )
        )
    if variants:
        out.append(
            Finding.of(
                "event_types",
                BLOCKING,
                f"{len(variants)} observed categor(ies) exist only as configurable "
                "model variants (one event type per form), and no form is the "
                "widest",
                "SMART does not record which form an observation was made on. "
                "When one form has every field of the others, with the same "
                "choices, and shows every field they show, the observations go "
                "to it. Here the forms differ: a field is on one and not on "
                "another, or holds other choices, or each form hides a field "
                "that another shows. A consolidated push stores its fields "
                "under other names, so it is not a fix. Run import-patrols "
                "with --allow-blocking to import the other patrols; these "
                "need a variant mapping (a follow-up).",
                [f"{h}: {', '.join(v)}" for h, v in sorted(variants.items())],
                affected=set().union(*[used[h] for h in variants]),
            )
        )
    return out


def check_collection_type(ctx: PreflightContext) -> list:
    multi = [
        (p["uuid"], w["uuid"])
        for p in ctx.bundle.patrols
        for leg in p["legs"]
        for w in leg["waypoints"]
        if sum(len(g["observations"]) for g in w["observation_groups"]) > 1
    ]
    incidents = [
        w["uuid"]
        for w in ctx.bundle.incidents
        if sum(len(g["observations"]) for g in w["observation_groups"]) > 1
    ]
    if not multi and not incidents:
        return []
    ets = ctx.once(
        "event_types", lambda: ctx.api.list_event_types(ctx.event_type_version)
    )
    v1 = ctx.once("event_types_v1", lambda: ctx.api.list_event_types("v1"))
    if any(
        e.get("value") == "incident_collection"
        and e.get("is_collection")
        and e.get("is_active", True)
        for e in list(ets) + list(v1)
    ):
        return []
    return [
        Finding.of(
            "collection_type",
            WARNING,
            f"{len(multi) + len(incidents)} waypoint(s) hold several observations but the site has "
            "no active collection event type, so their events import ungrouped",
            "Add or activate ER's incident_collection event type (EarthRanger "
            "admin > Event types) to group them; no other collection type is "
            "used.",
            [w for _, w in multi] + incidents,
            affected=[p for p, _ in multi],
        )
    ]


ALL_CHECKS = [
    check_feature_flag,
    check_permissions,
    check_patrol_types,
    check_segment_schema,
    check_choices,
    check_subjects,
    check_inactive_members,
    check_teams,
    check_event_types,
    check_collection_type,
    check_leg_span,
    check_time_coverage,
    check_timezone,
    check_language,
    check_observers,
    check_bundle_warnings,
]


def _section(title: str, findings: list) -> list:
    if not findings:
        return []
    out = [f"{title} ({len(findings)})"]
    for f in findings:
        out.append(f"- [{f.code}] {f.message}" + (f" ({f.count})" if f.count else ""))
        out.append(f"    fix: {f.fix}")
        shown = f.examples[:MAX_EXAMPLES]
        out += [f"    e.g. {e}" for e in shown]
        if len(f.examples) > len(shown):
            out.append(f"    … and {len(f.examples) - len(shown)} more (see --json)")
    out.append("")
    return out


def render_text(report: PreflightReport) -> str:
    ca = report.context.get("conservation_area") or {}
    lines = [
        f"Patrol preflight for {ca.get('name')} ({ca.get('id')}): "
        f"{report.context.get('patrols')} patrols, "
        f"{len(report.blocking)} blocking, {len(report.warnings)} warning(s)",
        "",
    ]
    lines += _section("BLOCKING", report.blocking)
    lines += _section("WARNING", report.warnings)
    if report.routing:
        lines.append("Observations by event type set:")
        for row in report.routing["sets"]:
            lines.append(
                f"  {row['prefix']} ({row['model'] or 'base data model'}): "
                f"{row[WAYPOINT_MODEL]} by the waypoint's model, "
                f"{row[CATEGORY]} by category, {row[BASE]} as the base data model"
            )
        lines += [
            f"  without an event type: {report.routing['without_route']}",
            f"  left out by choice: {report.routing[LEFT_OUT]}",
            "",
        ]
    if report.blocking and len(report.blocked_patrols) >= report.context.get(
        "patrols", 0
    ):
        lines.append(
            f"{len(report.blocking)} blocking finding(s): import-patrols will refuse "
            "to run; every patrol is affected."
        )
    elif report.blocking:
        lines.append(
            f"{len(report.blocking)} blocking finding(s): import-patrols will refuse "
            "to run "
            f"(or skip the {len(report.blocked_patrols)} affected patrols "
            "with --allow-blocking)."
        )
    else:
        lines.append("All clear: no blocking findings.")
    return "\n".join(lines)


def render_json(report: PreflightReport) -> str:
    import json

    return json.dumps(
        {
            "context": report.context,
            "exit_code": report.exit_code,
            "blocking": [f.to_dict() for f in report.blocking],
            "warnings": [f.to_dict() for f in report.warnings],
            "event_types_map": report.event_types_map,
            "polygon_event_types": sorted(report.polygon_event_types),
            "event_type_variants": report.event_type_variants,
            **(
                {
                    "event_type_routes": [
                        {
                            "model": model,
                            "category": hkey,
                            "event_type": r.value,
                            "set": r.set_index,
                            "rule": r.rule,
                        }
                        for (model, hkey), r in sorted(
                            report.event_type_routes.items(),
                            key=lambda kv: (kv[0][0] or "", kv[0][1]),
                        )
                    ],
                    "routing": report.routing,
                }
                if report.routing
                else {}
            ),
        },
        indent=1,
        ensure_ascii=False,
    )
