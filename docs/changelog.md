# Changelog

Notable changes by version. Every release is also published to
[PyPI](https://pypi.org/project/er-smart-sync/) and tagged on
[GitHub Releases](https://github.com/PADAS/earthranger-smart-utils/releases),
which carry the full commit-level history.

## Unreleased

## 0.23.0 — 2026-12-16

### Added

**The tracks phase reports its track points to `progress=`**: `points_total` and `points_done`, beside the patrol counts. A few patrols can hold most of an export's track points, so a time left worked out from patrols can be several times too long; work it out from the points.

### Fixed

**A patrol with a leg that does not end after it starts is no longer refused.** EarthRanger answers such a patrol with `start_time must be an earlier date than the end_time` and creates none of it. Three kinds of leg came out that way: one SMART stored with the same start and end, one timed by its only waypoint, and one whose day was entered with the end before the start. The first two now get a segment of one second, or of a second for each point of a track SMART recorded no times for, so that no two of its points share a time; the third is read the other way round. `segment_details.smart_.time_range` says which (`no_duration` or `end_before_start`). A patrol an earlier run failed on this is created by the next run.

## 0.22.0 — 2026-12-14

### Added

**Observations go to the event types of the model that recorded them.** A site can hold the base data model's event types and a set for each configurable model. `patrol-preflight` and `import-patrols` take `--event-type-set [CM_UUID=]PREFIX`, once for each set, in place of `--event-type-prefix` (`run_preflight(event_type_sets=...)`, `ImportOptions(event_type_sets=...)`). An observation goes to the set of the configurable model its waypoint names; else to the only configurable model's set that has its category; else to the base data model's set. A category that several of the models have is never given to one of them by a guess. Preflight warns of observations whose model is not among the sets (`observations_of_unloaded_model`) and, when the base data model's set is not given, of those with no event type, which the import leaves out (`observations_without_route`). The report carries `routing` and `event_type_routes`; each event carries `smart_.event_type_route`, and `smart_.configurable_model_uuid` when its waypoint names a model; the import counts `events_route_*`. The bundle schema accepts `configurable_model_uuid` on a patrol waypoint, as on an incident, and `waypoints_with_model` among the manifest's counts. What is imported is a separate choice: `--skip-model CM_UUID` leaves out the observations of the waypoints that name a model, `--skip-category [CM_UUID=]HKEY` those bound for one category of a set (`EventTypeSet.skip_categories`, `skip_models=`), and `import-patrols --skip-patrols-without-observations` the patrols with no observation. A patrol or an independent incident whose every observation is left out is not created; the import counts `observations_left_out`, `patrols_left_out` and `incidents_left_out`. Without the options nothing changes. See [Several event type sets](cli-reference/patrol-preflight.md#several-event-type-sets).

## 0.21.0 — 2026-12-14

### Fixed

**A SMART `LIST` attribute is a single-select field whatever its category allows.** A `LIST` on a category with `ismultiple="true"` became a multi-select field, an array, in both the v1 and the v2 event type. In SMART that flag says the observation can repeat on a waypoint; only an `MLIST` attribute takes several values. `import-patrols` already wrote a `LIST` value as one string, so the field and the imported events disagreed. Now `LIST` is a string field and `MLIST` alone is an array. An event type a site already has keeps its multi-select field until a push that updates event types; `--mode create-only` leaves it. A legacy v1 event type of the old shape is not changed: EarthRanger still cannot migrate it to v2 ("Couldn't determine field type for field"), and the push stops there as before.

## 0.20.1 — 2026-12-11

### Fixed

**A long configurable model name no longer fails the push.** EarthRanger names two permission sets after a new event category's display, and answers 500 ("value too long for type character varying(80)") when the display has more than 46 characters. The display is the category identifier and the model's name, with no limit. A display over 46 characters is now cut and ends with four hex digits of the whole name; a value over 67 characters, the length das stores, is cut the same way with eight. Shorter ones are unchanged, and a category already on the site is found by its value as before.

## 0.20.0 — 2026-12-10

### Added

**History of a category that is on several forms is imported to the widest form.** With `--cm-variant-mode split` a category that a configurable model has on several forms gets one event type per form, and SMART does not record which form an observation was made on. `patrol-preflight` stopped on such a category. It now reads the variants' schemas from the site: when every field they share has the same type and choice list, and one variant has every field and shows every field that any of them shows (and is a polygon type when any of them is), the category's observations are imported as events of that type, and the finding is a warning. Each such event lists the candidate types under `smart_.event_type_chosen_from`. When no variant is the widest the finding is blocking, as before; so it is when a variant's display on the site no longer matches its value. A variant of a category below is no longer counted as a variant of its parent. See [CM variant groups](concepts/cm-variants.md#importing-history-into-split-variants).

## 0.19.0 — 2026-12-10

### Added

**A SMART `POLYGON` attribute becomes the event's geometry.** `datamodel` builds a v2 event type with `geometry_type: "Polygon"` for a category that has an active `POLYGON` attribute, and gives the attribute no field. A push that updates event types makes a point type on the site a polygon type; `--mode create-only` leaves it and reports the difference under `other`. `import-patrols` reads each event type's geometry type from the site. An event of a polygon type carries a GeoJSON `geometry` and no `location`. An observation of such a type that has only a point gets an equilateral triangle around the waypoint, 10 m from the centre to each corner, marked `smart_synthetic: true` in the geometry's properties and `synthetic_geometry: true` in the event's SMART details, which also keep the waypoint's position. When the site's type is a point type the polygon is left out: `patrol-preflight` warns and the import counts `events_polygon_left_out`. The bundle schema accepts `POLYGON` as an attribute type. See [Polygon attributes](concepts/polygon-attributes.md).

## 0.18.0 — 2026-12-09

### Added

**A migrated event sorts by its SMART time.** Each event the patrol and incident import creates now carries `sort_at`, set to the same waypoint or incident time as `time`. EarthRanger shows `sort_at` as the event's `updated_at` and orders the feed by it, so a migrated event no longer sorts by the day of the load. das sets the value to the current time again when a file, a note or a child event is added, so an event with attachments and the parent of a multi-observation waypoint still show the load time. Events a previous run created are not changed.

## 0.17.1 — 2026-12-09

### Fixed

**`inspect-datamodel` and `list-cas` no longer ask for EarthRanger settings.** Neither command reaches EarthRanger, yet both refused to run without `--er-endpoint` and a token or a username and password, so an offline preview needed a placeholder token. Now `inspect-datamodel --from-file dm.xml --ca-identifier ID` runs as it is, and a `--config` file may leave out the `earthranger` block or its endpoint and credentials. Settings inspect does read from that block, such as `event_type_version` and `choices_base_url`, still apply when present. The commands that reach EarthRanger check for the endpoint and credentials as before.

## 0.17.0 — 2026-12-01

### Added

**`patrol-datamodel` says when the roster group it was given is not in the patrol configuration.** The run adds the ranger subjects to the group named with `--roster-group`, and das accepts them as patrol members only when the patrol configuration lists that group, or a group it is nested under, among its member subject groups. When it does not, the checklist now carries a `roster_group_unconfigured` item that names the group and the admin page. Before, the first sign was `patrol-preflight` reporting every member as not on the roster.

## 0.13.0 — 2026-11-19

### Changed

**`--mode create-only` leaves the dropdown options a site already has.** Before, the mode left existing event types alone and still rewrote the display text, order and active state of existing options, and deactivated options the model lacks. Now a create-only push (`datamodel --mode create-only`, `push_datamodel_files(mode="create-only")`) creates missing options and writes nothing to the rest. The statistics count options that differ and were left in `choices_skipped_by_mode`.

### Added

**The push reports how the site's event types differ from the model.** The statistics carry `event_type_differences`: one entry for each v2 event type the site has that the push would update, whether the mode updates it or leaves it. An entry names the event type and says what differs: its name, its active state, the fields only the site has (`site_only`), the fields only the model has (`smart_only`), the fields both have with different definitions (`changed`), and anything else (`other`). The CLI's summary prints the number of entries.

## 0.12.0 — 2026-11-19

### Added

**An additive push, for conservation areas that share event types on one site.** `push_datamodel_files(additive=True)` and `datamodel --from-file --additive` only add to what the site has:

- No choice option is deactivated. An option the pushed model lacks is left as it is, and an active option stays active even where the model has it inactive.
- No event type is deactivated, and one the site has active is left untouched by a model that has it retired.
- An existing event type keeps its event category, and new ones join the category the set's other types are in. A type belongs to the set when its value has the set's prefix, so a model with no category in common still joins.

An additive push needs v2 event types and is refused, before any write, for v1: a v1 event type keeps its options inside its schema, which a push replaces whole.

Without `additive` a push writes what it wrote before: the last model pushed decides which options are active and which category the types are in.

**The push's statistics carry `event_category`**, the category value its event types went to, and for an additive push `event_types_on_site`, how many of the set's event types the site already had.

## 0.11.0 — 2026-11-18

### Changed

**A bundle's tracks are read for one patrol at a time**, so the memory `import-patrols` and `patrol-preflight` need no longer grows with a conservation area's tracks. A bundle with an 800 MiB `tracks.json` needed about 3.5 GiB to load; the same tracks in a version 2 bundle need only the patrol being imported.

**Bundles of version 2 are read**: `tracks.jsonl` holds one track per line with a patrol's lines together, and `tracks.index.json` gives each patrol's byte range and counts. Version 1 bundles (`tracks.json`) are read as before, with the memory they needed before; re-export one with a current smart-able to get version 2.

**A track that cannot be read fails its patrol, not the bundle.** In a version 2 bundle a track is checked against the schema when its patrol is imported, so a bad one is that patrol's error and the rest are imported. The index is checked when the bundle is loaded.

**`Bundle.tracks` is a `TrackStore`**, no longer a list: `for_patrol(uuid)`, `points(uuid)`, `count(uuid)` and `patrol_uuids()`. It can still be iterated and has a length.

## 0.10.2 — 2026-11-13

### Fixed

**`events_reported_by` counts the events on the site with a reporter**, wherever they land (created, already there, or filled in by the reporters stage), not the ones planned: an event das rejected no longer counts as reported, and a reporters-only run counts what it filled.

## 0.10.1 — 2026-11-13

### Added

**Imported events carry `reported_by`**: the observer's subject, as SMART recorded it on the observation; an observation whose observer has no subject is reported by the leg's leader, else its first member. A waypoint's collection event reports as its first observation. A later run fills the field on events an earlier version left empty, with the ledger kept: the new `reporters` stage runs for a patrol whose events are done, reads each event (the patrol listing does not say) and patches the empty ones, and is marked only once every one is done, so a fill that fails part way finishes next time and a finished one costs no reads. `import-patrols` counts `events_reported_by` and `events_reported_by_backfilled`; preflight warns (`observers`) about observations nobody can be said to have reported.

## 0.10.0 — 2026-10-23

### Changed

**`import-patrols` runs in two phases**: every patrol with its events and photos first, then every patrol's tracks. A large batch of track points slowed the event writes after it, so the event phase now runs at a steady rate. A patrol whose events fail still gets its tracks and is reported failed. The `progress=` callback gains `phase` and `phase_skipped` and is called once at each phase start; `done`, `failed` and `phase_skipped` count within the phase.

**Track points are posted before the source is assigned to the leader**, which spares das a subject-source lookup and a queued status task per point; the assignment then triggers one recompute for its range.

### Fixed

**`--network-timeout` now bounds a request whose response never comes.** requests sends a missing timeout as an explicit unlimited one, which overrode the process-wide socket timeout the option set, so a site that accepted a request and never answered could hang an import indefinitely (one ran 17 hours on staging). Requests without their own timeout now get the configured one.

**An empty photo no longer fails its patrol.** SMART can keep a zero-length attachment, which EarthRanger rejects; it is now counted as `attachments_empty`, logged and skipped, like a photo missing from the bundle.

## 0.9.0 — 2026-10-21

### Added

**`run_import` accepts `progress=` and `stop=`** for library callers: a per-patrol progress callback and a `threading.Event` that ends the run before the next patrol starts (`ImportResult.stopped_early`). The CLI is unchanged.

**`ChecklistItem.to_dict()` and `PatrolDatamodelResult.checklist_dicts()`** for library callers: the patrol-datamodel admin checklist as plain dicts, ready to serialize as JSON.

**`er_smart_sync.datamodel_push.push_datamodel_files()`** pushes a SMART data model from a file as a function, so library callers can run the `datamodel --from-file` push without the CLI. Arguments that do not go together raise `PushArgumentError` (a `ValueError`) before anything is written.

**Subject change records in the run record carry the subject's name** (`"name"` beside `"id"`), so a dry run, whose ids are all `dry-run`, can still say which subjects it would create or change.

## 0.8.0 — 2026-10-15

### Changed

**`import-patrols` makes far fewer requests per patrol** — events are created
in lists of 20 (das writes a list atomically), the patrol read replaces one
probe per event, and a leader's track source is looked up once per run — and
gains `--workers N` to import N patrols at a time. Measured on staging in
October 2026, throughput is limited by das's per-record server work, so
`--workers 4` gained at most 1.2×; see the CLI reference's Speed section.
Re-run behaviour is unchanged; a rejected list or a duplicate id falls back to
one-at-a-time posting for that patrol only, and a patrol with a rejected event
is reported failed while its other events are still imported.

### Fixed

**`import-patrols`: whole-day leg times no longer stretch segments.** SMART
stores 00:00 to 23:59:59 on a leg day when nobody entered times. The import
took those as real and unioned them with the track, so every such segment
ran the whole day. They now count as unset, and the track, then the
waypoints, set the day's range. On SMART's demo bundle this affects 4 of 13
leg days. Re-run with a fresh `--ledger` to correct patrols already
imported: existing patrols are updated in place.

## 0.7.0 — 2026-10-13

### Added

**`import-patrols`.** Writes a smart-able bundle's patrol history into
EarthRanger: a patrol per SMART patrol with a segment per leg (team, leader,
members, times, universal fields and a `smart_` provenance block), an event
per observation linked to its segment (multi-observation waypoints as
incident collections, attachments posted once), and each leader's track as
location observations. Runs the preflight checks first; `--allow-blocking`
skips only the affected patrols. Re-runs write nothing new: ids are derived
from SMART uuids and every row is looked up before it is written, and a
ledger beside the bundle records finished stages. Retired members are
reactivated for the run and retired again. Exit 0, 1 when a patrol failed,
2 when preflight blocks (ERA-14139, ERA-14140, ERA-14141). Verified on
gundi-dev.staging with SMART's demo bundle: 5 patrols, 141 events with the
attachment, 232 track points; a re-run, and a re-run without the ledger,
wrote nothing. See [import-patrols](cli-reference/import-patrols.md).

## 0.6.0 — 2026-10-13

### Added

**`datamodel --bundle`.** With a smart-able migration bundle, parent or
inactive SMART categories that the bundle's observations use also get an
event type, created inactive, with the category's own and inherited
attributes. Without it, those historical observations would have no event
type to import against. v2 only. Verified on gundi-dev with SMART's demo
bundle: `animals.sign.` (a parent) and `humanactivity.rocksminerals.`
(inactive) were created inactive. The choice lists those categories use
are pushed with them. A category with no attributes gets a schema with no
fields. With `--cm-from-file`, observed data model categories the
configurable model lacks get inactive types under the model's prefix.
Choice options those historical categories need but the configurable model
omits are retained as inactive entries, including when the model's option
list is empty. They resolve historical values without widening the active
dropdowns.
**`patrol-preflight`.** A read-only check that an EarthRanger site is ready
for a smart-able bundle's patrols: the patrol_schemas flag, operator
permissions, patrol types, universal patrol fields, choices, subjects on the
roster das enforces, retired members, teams and event types, plus the
bundle's own warnings. Text or `--json`; exit 0, 2 when something blocks, 1
on error. Each blocking finding names the patrols it affects (ERA-14138).
Verified against gundi-dev.staging with SMART's demo bundle. The patrol
types, universal fields, choices, six subjects on the roster and the team
all passed. After the demo data model was pushed with `datamodel --bundle`,
the two observed categories SMART keeps no event type for (`animals.sign.`,
a parent, and `humanactivity.rocksminerals.`, retired) matched their
inactive event types with a warning; the run exited 0, with a second
warning for the inferred timezone.
`patrol-datamodel` now finds a patrol type an admin deactivated and
reactivates it, instead of trying to create a duplicate.
See [patrol-preflight](cli-reference/patrol-preflight.md).


**`patrol-datamodel`.** From a smart-able migration bundle, creates or
updates the ER patrol types (one per SMART transport), the universal patrol
fields and their choices, and the ranger subjects, then writes an admin
checklist for what the API cannot do (ERA-14137). Idempotent; honours
`--dry-run`; reads the bundle without SMART Connect. See
[patrol-datamodel](cli-reference/patrol-datamodel.md). Verified on
2026-10-13 against gundi-dev.staging with the `patrol_schemas` preview
feature on and SMART's demo conservation area as the bundle: a real run
created two patrol types, wrote the universal patrol fields, eleven choices
and seven ranger subjects, and the run after it reported everything
unchanged and made no writes. One of the seven was SMART's default `smart`
login; with the login rule below, a fresh site gets six, and the next
gundi-dev run deactivated the seventh. The first attempt showed that das's
meta-schema requires `deprecated` on every property; the builder now sets
it. The checklist named the demo's unlisted team, the missing roster group
and the patrol-type icons.

SMART logins that never went on a patrol, such as the `smart` admin every
SMART install creates, are not made ranger subjects, and a subject an
earlier run made for one is deactivated. Logins that did patrol stay
subjects. This reads `has_smart_login`, which smart-able bundles now carry.
A station with no name in SMART gets a readable placeholder instead of
its UUID; it is inactive unless a patrol uses it, and then the checklist
asks for a name. The patrol choice fields are site-wide, so the run changes
only options its bundle names and never deactivates another conservation
area's or an admin's. A custom patrol attribute that goes inactive is
deprecated and taken off the form rather than removed, so past segments
still validate. Each step's unexpected failure is recorded and the next
step runs. A legacy subject is matched by SMART employee id only when that
id is unique, since SMART reuses ids. `--er-token`, `--er-endpoint` and the
other connection flags now override just their own setting in `--config`.
Every real run that changes anything writes `patrol-datamodel-run-<time>.json`
beside the checklist: each write in order with the values it replaced, which
is what the undo guide now works from instead of searching the site. Backup
and record file names carry microseconds and never overwrite one another.
A custom attribute key too long for ER's 40-character choice field is
shortened with a hash suffix, a field an admin moved to another section
keeps a matching `parent`, and a manifest that is not a JSON object is
reported as an invalid bundle.

### Fixed

**`datamodel` re-runs no longer re-patch every v2 event type.** The v2
builder put a `choices` block in each choice field's UI schema. das's
metaschema has no such key and drops it on save, so every re-run saw a
difference and PATCHed all event types. The builder now emits only the keys
das accepts; the dropdown options still come from the `$ref` in the JSON
schema. Verified on gundi-dev: a re-run reports 39 of 39 event types
unchanged. Sites pushed before this need nothing: das never stored the key.

## 0.5.1 — 2026-10-12

### Fixed

**A failed patrol publish no longer looks like an oversized message.** The
patrol sync caught every publish error, logged it as "message too large",
and still advanced `patrol_last_poll_at`, so a publisher outage that
outlasted its own retries silently lost those patrols. Only an exception
whose class is named `MessageTooLargeError` is treated as oversized and
skipped; any other publish failure is re-raised, the window is not
advanced, and the next run retries it (the pre-0.5.0 behaviour).

## 0.5.0 — 2026-10-12

### Added

**Colliding v1 event types are migrated before a v2 push.** With
`event_type_version: v2`, the datamodel sync now calls EarthRanger's
`POST /api/v2.0/activity/eventtypes/migrate/` for SMART-derived values
that still exist as v1, then patches them to the library's schema.
Controlled by `migrate_legacy_v1` (default on) and
`--no-migrate-legacy-v1`; skipped under `--mode create-only`. New
run-summary counters `event_types_migrated`,
`event_types_migrate_errored` and `legacy_v1_snapshot_errored`.

### Changed

**Choice value rules now come from smartconnect-client.**
`sanitize_choice_value` and the over-100-character hash shortening are
imported from `smartconnect.choices` (smartconnect-client ≥ 1.15.0) so
cdip-routing can apply the inverse lookup from one definition. Output is
byte-for-byte unchanged.

## 0.4.0 — 2026-09-28

### Fixed

**Leaf categories that re-declare an inherited attribute no longer produce
rejected event types.** SMART lets a leaf category override an attribute it
inherits from a parent (commonly `isactive="false"` to disable it per
leaf). Both builders concatenated the leaf's own attributes with the
inherited ones, so the attribute appeared twice — ER rejected every such v2
event type with `Invalid JSON Schema: ... has non-unique elements at
ui.sections.section-1.leftColumn`, and the inherited active entry clobbered
the leaf's disable-override. First declaration (the leaf's own) now wins in
both the v2 and v1 builders.

**TREE attributes migrate identically from the base datamodel and a
Configurable Model (ERCS-8246).** The CM path previously surfaced only
top-level parent nodes — dropping every nested child option — while the
base path surfaced leaves only. smartconnect-client ≥ 1.13.0 flattens CM
tree curations to CM-leaves keyed by the same dotted paths as base-DM
options, and emits effective active flags (a leaf under a deactivated
branch arrives inactive). It also fixes MLIST attributes losing their
options entirely in file-based datamodel parses. The smartconnect-client
pin is now `>=1.14.0`, activating the converged behavior.

### Added

**The EarthRanger endpoint accepts a bare domain or scheme + host.**
`site.pamdas.org`, `https://site.pamdas.org`, and the full
`https://site.pamdas.org/api/v1.0` service root all normalize to the
service-root form, everywhere an ER endpoint is accepted: the YAML
`earthranger.endpoint` key, `--er-endpoint`, and `copy-event-type`'s
`--source-endpoint`/`--dest-endpoint`. An explicit `http://` scheme is
preserved for development servers.

**`copy-event-type` is now documented** — in the
[CLI reference](cli-reference/copy-event-type.md) and USAGE.md; the
command itself shipped earlier (#12).

## 0.3.3 — 2026-09-25

### Changed

**Choice lists are now shared across the event types of a datamodel sync.**
Previously every event type got its own copy of each dropdown's Choice
records, even when the SMART data model defined one option list used by many
categories — a large CA could create thousands of duplicate Choice rows.
Choice `field` names now hash the (CA, CM) scope plus the attribute key
instead of the event-type value (`dm{8-hex}_{attr_key}` replacing
`et{8-hex}_{attr_key}`), so all event types built from one datamodel
reference a single list per attribute.

Sharing is deliberately bounded to one CA and one Configurable Model:
different CAs can define the same attribute key with different options, and
each CM curates its own option subsets, so neither shares lists with the
other. The consolidate-mode variant discriminator remains per-event-type.

Re-syncing an existing site re-points event-type schemas at the shared
lists and leaves the legacy `et*_` Choice records in place (active but
unreferenced); historical events are unaffected because stored option
values are identical under both naming schemes. See
[Concept: ER Choice records](concepts/choices.md#how-field-names-are-derived).

### Fixed

**Inactive SMART options no longer migrate as active (ERCS-8246).** The
v2 choices builder hardcoded `is_active=true` on the base-datamodel path,
so options deactivated in SMART arrived active in EarthRanger (366 of 470
species options on one reported migration). Choices now carry the SMART
active flag; existing ER records are deactivated in place on the next
sync. The v1 builder excludes inactive options from its inline enums,
mirroring what its CM path already did.

## 0.3.2 — 2026-08-05

### Fixed

**`smart.use_language_code` is now honored by file-based syncs.**
`datamodel --from-file`, `choices`, and `inspect-datamodel` built their SMART
XML parsers from the `--smart-language` flag, whose default was `en`, and never
read the value loaded from `--config`. Setting `use_language_code: es` in the
config had no effect on those commands, so a data model carrying no English
labels resolved every display name to the literal string `n/a` — and the sync
pushed those to EarthRanger as if they were real names. `--smart-language` now
overrides the config only when you pass it explicitly.
([#13](https://github.com/PADAS/earthranger-smart-utils/issues/13))

If a site was already populated with `n/a` labels, no manual cleanup is needed:
re-run with the correct language and the existing records are corrected in
place. Event types and choices are both compared on `display` and patched when
it differs.

**`--smart-version` is no longer ignored when `--config` is used.** The flag
carried a `7.0` default, so an explicitly passed value was indistinguishable
from an absent one, and the config loader never applied it on top of a config
read from file — `smart.version` from the YAML always won and the flag was
silently discarded. This is the mirror image of the `use_language_code` bug
above, where the flag won and the config value was dropped; both trace back to
the same root, a flag default that hid whether the user had passed anything.

The version one affected behavior rather than presentation: SMART versions
below 7.5.3 need `smart_observation_uuid` patched onto outgoing events, so a
silently discarded `--smart-version` could change what the sync actually sent.

### Added

**Data-model syncs warn when no display name resolves.** SMART substitutes the
literal `n/a` whenever no `<names>` entry matches the requested language; it
does not raise or warn, so an unmatched language code produced a complete,
valid-looking data model with every label set to `n/a`. `datamodel`, `choices`,
and `inspect-datamodel` now detect that and name the codes the model actually
declares:

```
WARNING: All 645 SMART display names resolved to "n/a": the data model has no
labels in language 'en'. Available language code(s): es. Set
smart.use_language_code in your config (or pass --smart-language) to one of
these and re-run.
```

The warning requires a *wholesale* failure. A single untranslated label is
normal SMART data and stays silent.

### Documentation

- [Configuration](getting-started/config.md) gained a
  [Display names and languages](getting-started/config.md#display-names-and-languages)
  section covering how to read the `<languages>` block in a data-model XML
  before the first run.
- `--smart-language` and `--smart-version` help text now states the actual
  precedence: the flag overrides `--config`, and the built-in default applies
  only when neither is set.

## Earlier releases

`v0.3.1` and earlier predate this file. See
[GitHub Releases](https://github.com/PADAS/earthranger-smart-utils/releases)
for their notes.
