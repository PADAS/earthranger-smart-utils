import hashlib
import json
import logging
import pathlib
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from erclient import ERClient
from erclient.er_errors import (
    ERClientBadCredentials,
    ERClientNotFound,
    ERClientPermissionDenied,
)
from gundi_core.schemas import EREvent, ERObservation, ERPatrol, ERSubject
from gundi_core.schemas.v1 import StreamPrefixEnum
from packaging import version
from pydantic import parse_obj_as
from smartconnect import SmartClient
from smartconnect.er_sync_utils import (
    EREventType,
    er_event_type_schemas_equal,
    er_subjects_equal,
    get_subjects_from_patrol_data_model,
)

from .choices import build_choice_sets, upsert_choices
from .config import SyncConfig
from .defaults import (
    JsonFileStateStore,
    LocalFileStorage,
    NullPublisher,
    NullTracing,
)
from .smart_to_er import build_event_types
from .smart_to_er_v2 import ERV2EventType, build_event_types_v2
from .utils import describe_unresolved_language, unicode_to_ascii

logger = logging.getLogger(__name__)

# das: EventCategory.value is 67 characters; PermissionSet.name is 80, and the
# longest name das derives from a category's display adds 34 to it.
EVENT_CATEGORY_VALUE_MAX = 67
EVENT_CATEGORY_DISPLAY_MAX = 80 - len("View  Event Geographic Permissions")
# How much of a model's name an identifier must end with to count as naming
# it, when the identifier was cut and does not hold the whole name.
_CUT_NAME_MIN = 8


def _letters(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _before_model_name(identifier: str, cm_name: str) -> str | None:
    """What the identifier has before the configurable model's name, when it
    ends with that name; None when it does not, and "" when the identifier
    is the name and nothing else (the callers leave that one as it is: the
    base data model's category has the identifier alone as its value).

    A caller that derives the identifier from the model's name (smart-able's
    default is smart-<name>, cut to 30 characters) would otherwise get the
    name twice in the category. The two are compared by their letters and
    digits alone, because each side writes the separators its own way. The
    identifier ends with the name when a part of it that starts at a
    separator is the whole name, or the beginning of the name and at least
    8 letters long (a cut name)."""
    name = _letters(cm_name)
    if not name:
        return None
    for i in range(len(identifier)):
        if i and identifier[i - 1] not in "_- ":
            continue
        tail = _letters(identifier[i:])
        if tail and name.startswith(tail):
            if tail == name or len(tail) >= _CUT_NAME_MIN:
                return identifier[:i].rstrip("_- ")
    return None


# Exceptions that should never be retried — they reflect permanent client errors.
_NON_RETRIABLE_ER_ERRORS = (
    ERClientNotFound,
    ERClientBadCredentials,
    ERClientPermissionDenied,
)

# erclient flattens 4xx validation errors into ERClientException with the
# server's message embedded in the string. Retrying these wastes ~7s per
# event-type before the caller's recovery path (e.g. patch-on-duplicate)
# ever gets to run. Bail out immediately when the message matches a known
# permanent failure mode.
_NON_RETRIABLE_ER_MESSAGE_SUBSTRINGS = (
    "already exists",
    "duplicate key",
    "does not exist",
    "Invalid JSON Schema",
    # Postgres-level varchar overflow (e.g. choices `value`/`display` > 100).
    # Surfaces as 500 not 4xx, but is just as deterministic and unfixable
    # by retry.
    "value too long",
)

# ER's server-side v1 -> v2 event type conversion. Versionless path under
# the v2 API root; `dry_run` defaults to true server-side, so it is always
# sent explicitly.
_MIGRATE_PATH = "activity/eventtypes/migrate/"
# Values per migrate request; keeps each request small for large CAs.
_MIGRATE_BATCH_SIZE = 50


def _is_permanent_er_error(exc: BaseException) -> bool:
    msg = str(exc)
    return any(s in msg for s in _NON_RETRIABLE_ER_MESSAGE_SUBSTRINGS)


def _retry(fn, *, max_attempts: int = 4, base_delay: float = 1.0, **kwargs):
    """Call fn(**kwargs) with exponential-backoff retries on transient errors.

    Retries any exception except those in _NON_RETRIABLE_ER_ERRORS or whose
    message matches _NON_RETRIABLE_ER_MESSAGE_SUBSTRINGS. We retry broadly
    because erclient maps several transient failure modes (5xx, gateway
    errors, connection errors) onto distinct exceptions, and the cost of an
    unnecessary retry is bounded by max_attempts.
    """
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn(**kwargs)
        except _NON_RETRIABLE_ER_ERRORS:
            raise
        except Exception as e:
            if _is_permanent_er_error(e):
                raise
            last_exc = e
            if attempt == max_attempts:
                raise
            delay = base_delay * (2 ** (attempt - 1))
            logger.warning(
                "ER call failed (attempt %d/%d), retrying in %.1fs: %s",
                attempt,
                max_attempts,
                delay,
                e,
            )
            time.sleep(delay)
    raise last_exc  # pragma: no cover — unreachable


def _summarize_value_diff(new, existing) -> str:
    """Diff two arbitrary JSON-shaped values (dict, list, scalar)."""
    if isinstance(new, dict) and isinstance(existing, dict):
        return _summarize_schema_diff(new, existing)
    if isinstance(new, list) and isinstance(existing, list):
        return _summarize_list_diff(new, existing)
    if type(new) is not type(existing):
        return (
            f"type-mismatch new={type(new).__name__}({new!r}) "
            f"existing={type(existing).__name__}({existing!r})"
        )
    n_repr = repr(new)
    e_repr = repr(existing)
    if len(n_repr) > 120 or len(e_repr) > 120:
        return f"new={n_repr[:120]}... existing={e_repr[:120]}..."
    return f"new={n_repr} existing={e_repr}"


def _summarize_list_diff(new: list, existing: list) -> str:
    """Compact diff of two lists at the same nesting level."""
    if len(new) != len(existing):
        return (
            f"length new={len(new)} existing={len(existing)} "
            f"(first new={new[:2]!r}; first existing={existing[:2]!r})"
        )
    for i, (n, e) in enumerate(zip(new, existing)):
        if n != e:
            return f"first-diff-at-index={i}: {_summarize_value_diff(n, e)}"
    return "(equal but != returned True?)"


def _parsed_schema(raw) -> dict:
    """A v2 schema as a dict: ER returns it as a JSON string on GET."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
    return raw if isinstance(raw, dict) else {}


def _fields_and_rest(schema: dict) -> tuple:
    """A v2 schema's fields (``json.properties``, None when it has none) and
    the schema without them."""
    json_part = schema.get("json")
    props = json_part.get("properties") if isinstance(json_part, dict) else None
    if not isinstance(props, dict):
        return None, schema
    rest = {**schema, "json": {k: v for k, v in json_part.items() if k != "properties"}}
    return props, rest


def _geometry_type_differs(event_type, existing: dict) -> bool:
    """Whether the planned type records a geometry the site's type does not.
    Only a planned type that names one (a category with a POLYGON attribute)
    is compared: the others leave the site's geometry type as it is."""
    planned = getattr(event_type, "geometry_type", None)
    return bool(planned) and planned != existing.get("geometry_type")


def event_type_difference(event_type, existing: dict) -> dict:
    """How a version 2 event type on the site differs from the planned one.

    For a caller that must say what an update would replace, or what leaving
    the site's event type alone leaves out. Field keys are the keys of the
    schema's ``json.properties``. ``other`` is true for a difference outside
    the name, the active state and the fields (read-only flag, category,
    geometry type, layout), and when either schema has no fields to compare.
    """
    site_only: list = []
    smart_only: list = []
    changed: list = []
    other = (
        bool(getattr(event_type, "readonly", False))
        != bool(existing.get("readonly", False))
        or event_type.category != existing.get("category")
        or _geometry_type_differs(event_type, existing)
    )
    # as _event_type_needs_update: a planned inactive type's schema is not written
    if event_type.is_active and event_type.event_schema:
        new, new_rest = _fields_and_rest(_parsed_schema(event_type.event_schema))
        old, old_rest = _fields_and_rest(_parsed_schema(existing.get("schema")))
        if new is None or old is None:
            other = True
        else:
            site_only = sorted(set(old) - set(new))
            smart_only = sorted(set(new) - set(old))
            changed = sorted(k for k in set(new) & set(old) if new[k] != old[k])
            other = other or new_rest != old_rest
    return {
        "value": event_type.value,
        "display": existing.get("display"),
        "name": event_type.display != existing.get("display"),
        "active": event_type.is_active != existing.get("is_active"),
        "site_only": site_only,
        "smart_only": smart_only,
        "changed": changed,
        "other": other,
    }


def _summarize_schema_diff(new: dict, existing: dict) -> str:
    """Compact human-readable diff of two schema dicts for debugging."""
    if not isinstance(new, dict) or not isinstance(existing, dict):
        return (
            f"type-mismatch new={type(new).__name__} existing={type(existing).__name__}"
        )

    new_keys = set(new.keys())
    existing_keys = set(existing.keys())
    only_new = new_keys - existing_keys
    only_existing = existing_keys - new_keys
    common = new_keys & existing_keys

    diffs = []
    if only_new:
        diffs.append(f"keys-only-in-new={sorted(only_new)}")
    if only_existing:
        diffs.append(f"keys-only-in-existing={sorted(only_existing)}")
    for k in sorted(common):
        if new[k] != existing[k]:
            n_repr = repr(new[k])
            e_repr = repr(existing[k])
            if len(n_repr) > 120 or len(e_repr) > 120:
                if isinstance(new[k], dict) and isinstance(existing[k], dict):
                    diffs.append(
                        f"{k}: {{ {_summarize_schema_diff(new[k], existing[k])} }}"
                    )
                elif isinstance(new[k], list) and isinstance(existing[k], list):
                    diffs.append(
                        f"{k}: [ {_summarize_list_diff(new[k], existing[k])} ]"
                    )
                else:
                    diffs.append(
                        f"{k}: new={n_repr[:120]}... existing={e_repr[:120]}..."
                    )
            else:
                diffs.append(f"{k}: new={n_repr} existing={e_repr}")
    return "; ".join(diffs) or "(equal but != returned True?)"


def _is_message_too_large(exc: BaseException) -> bool:
    """True for a publisher's oversize-message error, matched by class name.

    The library has no Pub/Sub dependency (it is an optional extra), so the
    google ``MessageTooLargeError`` is recognised by name instead of by import.
    """
    return any(cls.__name__ == "MessageTooLargeError" for cls in type(exc).__mro__)


def _category_value(category) -> str | None:
    """An event type's category as ER returns it: a value, or an object with one."""
    if isinstance(category, dict):
        return category.get("value")
    return category or None


_UUID_THEN_UNDERSCORE = re.compile(
    r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}_"
)


def _set_prefix(ca_uuid: str, cm: dict | None) -> str:
    """What every event type value of one (CA, CM) scope starts with; see
    choices.event_type_value_for."""
    if cm:
        return f"{ca_uuid}_{cm['cm_uuid']}_".lower()
    return f"{ca_uuid}_".lower()


def _has_set_prefix(value, prefix: str | None) -> bool:
    if not prefix or not isinstance(value, str) or not value.startswith(prefix):
        return False
    # "<ca>_" also begins every "<ca>_<cm uuid>_..." value: those are another set
    return not _UUID_THEN_UNDERSCORE.match(value[len(prefix) :])


class ERSmartSynchronizer:
    """Synchronizes data between SMART Connect and EarthRanger.

    Supports three flows:
    1. Datamodel sync (SMART -> ER): Push event categories and event types
    2. Event sync (ER -> SMART): Forward events via message publishing
    3. Patrol sync (ER -> SMART): Forward patrols via message publishing
    """

    def __init__(
        self,
        config: SyncConfig,
        *,
        er_client: ERClient | None = None,
        smart_client: SmartClient | None = None,
        publisher=None,
        file_storage=None,
        state_store=None,
        tracing=None,
        observations_topic: str = "",
    ):
        self.config = config

        self.publisher = publisher or NullPublisher()
        self.file_storage = file_storage or LocalFileStorage()
        self.state_store = state_store or JsonFileStateStore()
        self.tracing = tracing or NullTracing()
        self.observations_topic = observations_topic
        self._er_event_categories_cache: list | None = None
        self._er_event_types_cache: list | None = None
        # v1 event types still in the tenant, snapshotted once per datamodel
        # run; None outside a run. Only populated for v2 pushes with
        # migrate_legacy_v1 on.
        self._er_v1_event_types_cache: list | None = None
        # Datamodel-sync mode: "both", "create-only", or "update-only".
        # Drives whether create_or_update_er_event_types skips creates or updates.
        self.sync_mode: str = "both"
        self.skip_choices: bool = False
        self._event_type_version: str = config.earthranger.event_type_version
        self._cm_variant_mode: str = config.earthranger.cm_variant_mode
        # Category hkeys historical observations use (datamodel --bundle):
        # parent or inactive ones among them get inactive v2 event types.
        self.observed_categories: set[str] = set()
        # Datamodel-sync run summary counters, populated by create_or_update_er_event_types.
        self.datamodel_stats: dict[str, int] = {
            "categories_created": 0,
            "categories_existing": 0,
            "event_types_created": 0,
            "event_types_updated": 0,
            "event_types_unchanged": 0,
            "event_types_skipped_by_mode": 0,
            "event_types_skipped_by_conflict": 0,
            "event_types_errored": 0,
            "legacy_v1_snapshot_errored": 0,
            "event_types_migrated": 0,
            "event_types_migrate_errored": 0,
            "choices_created": 0,
            "choices_updated": 0,
            "choices_unchanged": 0,
            "choices_deactivated": 0,
            "choices_skipped_by_mode": 0,
            # v2 event types on the site that differ from the plan, whether
            # this run updates them or leaves them: see event_type_difference
            "event_type_differences": [],
            "choices_errored": 0,
            # the category value the last push put its event types in
            "event_category": "",
            # additive pushes: how many of the set's event types the site had
            "event_types_on_site": 0,
        }
        # An additive push only adds to what is on the site: for event types
        # and choice lists several conservation areas share. Set by the caller,
        # like sync_mode.
        self.additive = False

        if er_client:
            self.er_client = er_client
        else:
            self.er_client = ERClient(
                service_root=config.earthranger.endpoint,
                username=config.earthranger.login,
                password=config.earthranger.password,
                token=config.earthranger.token,
                client_id=config.earthranger.client_id,
                provider_key=config.smart.provider_key,
            )

        if smart_client:
            self.smart_client = smart_client
        else:
            self.smart_client = SmartClient(
                api=config.smart.endpoint,
                username=config.smart.login,
                password=config.smart.password,
                version=config.smart.version,
                use_language_code=config.smart.use_language_code,
                read_timeout=300.0,
                connect_timeout=10.0,
            )

    # ──────────────────────────────────────────────
    # Flow 1: Datamodel sync (SMART -> EarthRanger)
    # ──────────────────────────────────────────────

    def synchronize_datamodel(self) -> None:
        """Synchronize SMART Connect data models to EarthRanger.

        Iterates through all conservation areas (CAs) and configurable models
        configured in ``self.config.smart`` and pushes their data models to the
        corresponding EarthRanger instance.
        """
        ca_uuids = self.config.smart.ca_uuids
        total = len(ca_uuids)
        # Snapshot ER state once per run. push_smart_ca_datamodel_to_earthranger
        # updates these in-place when it creates new categories so each CA sees
        # the prior CA's writes.
        self._er_event_categories_cache = self.er_client.get_event_categories()
        self._er_event_types_cache = self.er_client.get_event_types(
            include_inactive=True,
            include_schema=True,
            version=self._event_type_version,
        )
        self._er_v1_event_types_cache = self._fetch_legacy_v1_snapshot()
        try:
            for idx, ca_uuid in enumerate(ca_uuids, start=1):
                logger.info("Syncing CA %d/%d (%s)", idx, total, ca_uuid)
                ca = self.smart_client.get_conservation_area(ca_uuid=ca_uuid)

                self.push_smart_datamodel_to_earthranger(smart_ca_uuid=ca_uuid, ca=ca)

                configurable_model_list = (
                    self.config.smart.configurable_models_lists.get(ca_uuid)
                )
                if not configurable_model_list:
                    logger.info(
                        "No configurable models found for CA %s (%s)",
                        ca.label,
                        ca_uuid,
                    )
                    continue

                for cm in configurable_model_list:
                    cm_uuid = cm.get("uuid")
                    if cm.get("use_with_earth_ranger", True):
                        logger.info(
                            "Pushing Configurable Model %s (%s) to EarthRanger",
                            cm.get("name"),
                            cm_uuid,
                        )
                        self.push_smart_datamodel_to_earthranger(
                            smart_ca_uuid=ca_uuid, ca=ca, smart_cm_uuid=cm_uuid
                        )
                    else:
                        logger.info(
                            "Configurable Model %s (%s) is not enabled for use with EarthRanger",
                            cm.get("name"),
                            cm_uuid,
                        )
        finally:
            self._er_event_categories_cache = None
            self._er_event_types_cache = None
            self._er_v1_event_types_cache = None
            logger.info(
                "Datamodel sync summary: %s",
                ", ".join(
                    f"{k}={len(v) if isinstance(v, list) else v}"
                    for k, v in self.datamodel_stats.items()
                ),
            )

    def push_smart_datamodel_to_earthranger(
        self, *, smart_ca_uuid=None, ca=None, smart_cm_uuid=None
    ) -> None:
        dm = self.smart_client.get_data_model(ca_uuid=smart_ca_uuid)

        if smart_cm_uuid:
            cm = self.smart_client.get_configurable_data_model(cm_uuid=smart_cm_uuid)
        else:
            cm = None

        ca_identifier = self.get_identifier_from_ca_label(ca.label)
        if not ca_identifier:
            raise ValueError(
                f"Could not extract a CA identifier from SMART label "
                f"{ca.label!r} (ca_uuid={smart_ca_uuid}). The label must "
                f"contain a bracketed short code, e.g. 'Foasf Reserve [FOASF]'. "
                f"Fix the label in SMART Connect, or use --from-file with "
                f"an explicit --ca-identifier."
            )

        return self.push_smart_ca_datamodel_to_earthranger(
            dm=dm,
            smart_ca_uuid=smart_ca_uuid,
            ca_identifier=ca_identifier,
            cm=cm,
        )

    def push_smart_ca_datamodel_to_earthranger(
        self,
        *,
        dm=None,
        smart_ca_uuid: str | None = None,
        ca_identifier: str | None = None,
        cm=None,
    ) -> None:
        if not dm:
            raise ValueError("dm is required")
        if not smart_ca_uuid:
            raise ValueError("smart_ca_uuid is required")
        if not ca_identifier:
            raise ValueError("ca_identifier is required")

        dm_dict = dm.export_as_dict()
        cdm_dict = cm.export_as_dict() if cm else None

        if warning := describe_unresolved_language(
            self.config.smart.use_language_code, [dm, cm]
        ):
            logger.warning(
                "%s Pushing these placeholder labels to ER anyway.",
                warning,
                extra=dict(ca_uuid=smart_ca_uuid),
            )

        if self._event_type_version == "v2" and not self.skip_choices:
            choice_sets = build_choice_sets(
                dm=dm_dict,
                cm=cdm_dict,
                ca_uuid=smart_ca_uuid,
                cm_variant_mode=self._cm_variant_mode,
                observed_categories=self.observed_categories,
            )
            choices_stats = upsert_choices(
                er_client=self.er_client,
                choice_sets=choice_sets,
                deactivate_orphans=not self.additive,
                keep_active=self.additive,
                create_only=self.sync_mode == "create-only",
            )
            self.datamodel_stats["choices_created"] += choices_stats.created
            self.datamodel_stats["choices_updated"] += choices_stats.updated
            self.datamodel_stats["choices_unchanged"] += choices_stats.unchanged
            self.datamodel_stats["choices_deactivated"] += choices_stats.deactivated
            self.datamodel_stats["choices_skipped_by_mode"] += (
                choices_stats.skipped_by_mode
            )
            self.datamodel_stats["choices_errored"] += choices_stats.errored

            if choices_stats.errored > 0:
                logger.warning(
                    "Aborting event-type push for CA %s: %d choice "
                    "operations failed. Investigate the choice errors above "
                    "before re-running.",
                    smart_ca_uuid,
                    choices_stats.errored,
                    extra=dict(
                        ca_uuid=smart_ca_uuid,
                        choices_errored=choices_stats.errored,
                    ),
                )
                return

        if self._event_type_version == "v2":
            event_types = build_event_types_v2(
                dm=dm_dict,
                cm=cdm_dict,
                ca_uuid=smart_ca_uuid,
                ca_identifier=ca_identifier,
                choices_base_url=self.config.earthranger.choices_base_url,
                cm_variant_mode=self._cm_variant_mode,
                observed_categories=self.observed_categories,
            )
            if self._er_v1_event_types_cache is None and self._migration_enabled():
                # Direct push (e.g. --from-file): no run-level snapshot yet.
                self._er_v1_event_types_cache = self._fetch_legacy_v1_snapshot()
            if not self._migrate_legacy_for(event_types):
                return
        else:
            event_types = build_event_types(
                dm=dm_dict,
                cm=cdm_dict,
                ca_uuid=smart_ca_uuid,
                ca_identifier=ca_identifier,
            )

        if self._er_event_categories_cache is not None:
            existing_event_categories = self._er_event_categories_cache
        else:
            existing_event_categories = self.er_client.get_event_categories()
        logger.info(
            "ER returned %s event categories",
            len(existing_event_categories)
            if isinstance(existing_event_categories, list)
            else f"non-list({type(existing_event_categories).__name__})",
        )
        event_category_value = self.calculate_event_category_value(
            ca_label=ca_identifier,
            cm_label=getattr(cm, "_name", None),
        )
        # A site that has the category from before the model was named once
        # keeps it: its event types are there.
        doubled = self.calculate_event_category_value(
            ca_label=ca_identifier, cm_label=getattr(cm, "_name", None), doubled=True
        )
        if doubled != event_category_value and any(
            isinstance(x, dict) and x.get("value") == doubled
            for x in existing_event_categories or []
        ):
            event_category_value = doubled
        existing_event_types = None
        if self.additive:
            existing_event_types = self._existing_event_types()
            shared, on_site = self._category_of_existing(
                event_types,
                existing_event_types,
                prefix=_set_prefix(smart_ca_uuid, cdm_dict),
            )
            self.datamodel_stats["event_types_on_site"] = on_site
            if shared:
                # the set is already on the site: its new types join it there
                event_category_value = shared
        self.datamodel_stats["event_category"] = event_category_value

        event_category_display = self.event_category_display(
            ca_identifier, getattr(cm, "_name", None) if cm else None
        )
        event_category = next(
            (
                x
                for x in existing_event_categories
                if x.get("value") == event_category_value
            ),
            None,
        )

        if not event_category:
            if self.sync_mode == "update-only":
                logger.info(
                    "update-only mode: skipping creation of missing category %s",
                    event_category_value,
                )
                self.datamodel_stats["event_types_skipped_by_mode"] += len(event_types)
                return
            logger.info(
                "Event Category not found in destination ER, creating now ...",
                extra=dict(value=event_category_value, display=event_category_display),
            )

            event_category = dict(
                value=event_category_value, display=event_category_display
            )
            try:
                _retry(self.er_client.post_event_category, data=event_category)
                logger.info(
                    "Successfully created event category",
                    extra=dict(
                        value=event_category_value,
                        display=event_category_display,
                    ),
                )
                self.datamodel_stats["categories_created"] += 1
                if self._er_event_categories_cache is not None:
                    self._er_event_categories_cache.append(event_category)
            except Exception as e:
                error_message = str(e)
                if "duplicate key value violates unique constraint" in error_message:
                    logger.warning(
                        "Event category already exists; re-fetching and continuing",
                        extra=dict(
                            value=event_category_value,
                            display=event_category_display,
                            error=error_message,
                        ),
                    )
                    existing_event_categories = self.er_client.get_event_categories()
                    refetched = next(
                        (
                            x
                            for x in existing_event_categories
                            if x.get("value") == event_category_value
                        ),
                        None,
                    )
                    event_category = refetched or event_category
                    self.datamodel_stats["categories_existing"] += 1
                else:
                    logger.error(
                        "Failed to create event category for some unknown reason. Will raise an error and stop the task.",
                        extra=dict(
                            value=event_category_value,
                            display=event_category_display,
                            error=error_message,
                        ),
                    )
                    raise
        else:
            self.datamodel_stats["categories_existing"] += 1

        self.create_or_update_er_event_types(
            event_category=event_category,
            event_types=event_types,
            existing_event_types=existing_event_types,
        )
        logger.info(
            f"Finished syncing {len(event_types)} event_types for event_category {event_category.get('display')}"
        )

    # ──────────────────────────────────────────────
    # Legacy v1 -> v2 conversion
    # ──────────────────────────────────────────────

    def _migration_enabled(self) -> bool:
        # An in-place v1 -> v2 conversion updates an existing record, so
        # ``--mode create-only`` must not trigger it. Colliding values then
        # reach the conflict path in _create_event_type and are skipped.
        return (
            self._event_type_version == "v2"
            and self.config.earthranger.migrate_legacy_v1
            and self.sync_mode != "create-only"
        )

    def _fetch_legacy_v1_snapshot(self) -> list:
        """v1 event types in the tenant, or [] when none can be listed.

        The v1 list stays readable after EarthRanger's 2026-10-15 sunset
        (only v1 writes end), so a failure here is a missing endpoint on an
        old release or a transient error. Neither should block the v2
        push: it degrades to "nothing to migrate", colliding values are
        skipped by the conflict path, and the next run retries.
        """
        if not self._migration_enabled():
            if (
                self.sync_mode == "create-only"
                and self._event_type_version == "v2"
                and self.config.earthranger.migrate_legacy_v1
            ):
                logger.info(
                    "--mode create-only: leaving legacy v1 event types "
                    "unconverted; colliding values will be skipped"
                )
            return []
        try:
            return (
                _retry(
                    self.er_client.get_event_types,
                    include_inactive=True,
                    include_schema=False,
                    version="v1",
                )
                or []
            )
        except ERClientNotFound:
            logger.warning(
                "This EarthRanger release has no v1 event type list; "
                "skipping legacy migration this run"
            )
            return []
        except Exception:
            logger.error(
                "Could not list v1 event types; skipping legacy migration this run",
                exc_info=True,
            )
            self.datamodel_stats["legacy_v1_snapshot_errored"] += 1
            return []

    def migrate_legacy_event_types(self, values: list[str]) -> list[dict]:
        """Convert the given v1 event type values to v2 in place.

        Returns ER's per-type results, each
        ``{"event_type", "v2_schema", "warnings", "errors", "metadata"}``.
        An empty ``errors`` list means the record is now v2. Under
        ``DryRunERClient`` every value is reported as converted, so a dry
        run mirrors a successful live run. Any other non-list response is
        logged and yields no results, which the caller counts as failures.
        """
        logger.info(
            "Migrating %d legacy v1 event types to v2",
            len(values),
            extra=dict(values=values),
        )
        results: list[dict] = []
        for i in range(0, len(values), _MIGRATE_BATCH_SIZE):
            batch = list(values[i : i + _MIGRATE_BATCH_SIZE])
            try:
                chunk = _retry(
                    self.er_client._post,
                    path=_MIGRATE_PATH,
                    payload={"dry_run": False, "event_types": batch},
                    base_url=self.er_client._api_root("v2.0"),
                )
            except Exception:
                # Earlier batches are converted on ER; keep their results so
                # the caller counts only the failed and unattempted values.
                if not results:
                    raise
                logger.exception(
                    "Legacy v1 migration request failed after %d results; "
                    "%d values were not attempted",
                    len(results),
                    len(values) - i,
                    extra=dict(values=values[i:]),
                )
                break
            if isinstance(chunk, list):
                entries = [r for r in chunk if isinstance(r, dict)]
                if len(entries) != len(chunk):
                    logger.warning(
                        "Ignoring %d malformed entries in the event type "
                        "migrate response",
                        len(chunk) - len(entries),
                        extra=dict(values=batch),
                    )
                results.extend(entries)
            elif isinstance(chunk, dict) and chunk.get("dry_run"):
                results.extend(
                    {
                        "event_type": v,
                        "v2_schema": None,
                        "warnings": [],
                        "errors": [],
                        "dry_run": True,
                    }
                    for v in batch
                )
            else:
                logger.warning(
                    "Unexpected response from the event type migrate "
                    "endpoint (%s); treating %d values as not migrated",
                    type(chunk).__name__,
                    len(batch),
                    extra=dict(values=batch),
                )
        return results

    def _migrate_legacy_for(self, event_types) -> bool:
        """Migrate v1 records whose value collides with ``event_types``.

        Returns False when any migration failed, so the caller aborts this
        CA's push (same policy as a choice-upsert error) and the next
        scheduled run retries. Values not in the v1 snapshot, including
        inactive SMART categories and hand-made types, are never sent.
        """
        if not self._migration_enabled() or not self._er_v1_event_types_cache:
            return True
        v1_values = {x.get("value") for x in self._er_v1_event_types_cache}
        targets = list(
            dict.fromkeys(et.value for et in event_types if et.value in v1_values)
        )
        if not targets:
            return True

        try:
            results = self.migrate_legacy_event_types(targets)
        except ERClientNotFound:
            logger.error(
                "EarthRanger has no event type migrate endpoint (needs "
                "2.146.1 or newer); cannot convert legacy v1 types for this "
                "CA. Legacy v1 event types %s could not be migrated",
                targets,
                extra=dict(values=targets),
            )
            self.datamodel_stats["event_types_migrate_errored"] += len(targets)
            return False
        except Exception:
            logger.exception(
                "Legacy v1 migration request failed; legacy v1 event types "
                "could not be migrated, aborting this CA's push",
                extra=dict(values=targets),
            )
            self.datamodel_stats["event_types_migrate_errored"] += len(targets)
            return False
        migrated = [
            r["event_type"]
            for r in results
            if r.get("event_type") and not r.get("errors")
        ]
        failed = [r for r in results if r.get("event_type") and r.get("errors")]
        reported = {r.get("event_type") for r in results}
        missing = [v for v in targets if v not in reported]

        refresh_failed = False
        unseen: list[str] = []
        if migrated or failed or missing:
            # The converted records are v2 now; refresh so compare-and-patch
            # sees them instead of attempting a conflicting POST. The same
            # snapshot tells us which "failures" were already v2.
            try:
                v2_list = (
                    _retry(
                        self.er_client.get_event_types,
                        include_inactive=True,
                        include_schema=True,
                        version="v2",
                    )
                    or []
                )
                if self._er_event_types_cache is not None:
                    self._er_event_types_cache = v2_list
                v2_values = {x.get("value") for x in v2_list}
            except Exception:
                refresh_failed = True
                v2_values = set()
                logger.exception(
                    "Could not refresh the v2 event type snapshot after "
                    "legacy v1 migration"
                )
            for r in [r for r in failed if r.get("event_type") in v2_values]:
                failed.remove(r)
                migrated.append(r["event_type"])
                logger.info(
                    "Legacy v1 event type %r is already v2",
                    r["event_type"],
                )
            for v in [v for v in missing if v in v2_values]:
                missing.remove(v)
                migrated.append(v)
                logger.info("Legacy v1 event type %r is already v2", v)
            if not refresh_failed:
                # A live success the refreshed list does not show would let
                # compare-and-patch POST a duplicate and skip the record,
                # leaving its schema unpatched. Treat it as not migrated.
                dry_run = {r.get("event_type") for r in results if r.get("dry_run")}
                unseen = [
                    v for v in migrated if v not in v2_values and v not in dry_run
                ]
                if unseen:
                    migrated = [v for v in migrated if v not in unseen]
                    logger.error(
                        "ER reported legacy v1 event types as migrated but the "
                        "refreshed v2 list does not show them; treating as not "
                        "migrated: %s",
                        unseen,
                        extra=dict(values=unseen),
                    )

        n_failed = len(failed) + len(missing) + len(unseen)
        self.datamodel_stats["event_types_migrated"] += len(migrated)
        self.datamodel_stats["event_types_migrate_errored"] += n_failed

        for r in failed:
            logger.error(
                "Legacy v1 event type %r could not be migrated: %s",
                r.get("event_type"),
                [e.get("message") for e in r.get("errors", [])],
                extra=dict(value=r.get("event_type"), errors=r.get("errors")),
            )
        if missing:
            logger.error(
                "No migration result for legacy v1 event types; they "
                "could not be migrated: %s",
                missing,
                extra=dict(values=missing),
            )
        if migrated:
            logger.info(
                "Migrated %d legacy v1 event types: %s",
                len(migrated),
                migrated,
            )
            self._er_v1_event_types_cache = [
                x
                for x in self._er_v1_event_types_cache
                if x.get("value") not in migrated
            ]
            if refresh_failed:
                logger.error(
                    "Migrated legacy v1 event types but could not refresh "
                    "the v2 snapshot; aborting this CA's push (next run "
                    "will see them as v2)"
                )
                return False
        if n_failed:
            logger.warning(
                "Aborting event-type push for this CA: %d legacy v1 event "
                "types could not be migrated. Fix them in ER (or run with "
                "migrate_legacy_v1 off) and re-run.",
                n_failed,
            )
            return False
        return True

    @staticmethod
    def calculate_event_category_value(
        ca_label: str, cm_label: str | None = None, *, doubled: bool = False
    ) -> str:
        """The event category's value: the identifier, then the configurable
        model's name. When the identifier already ends with the model's name
        (see `_before_model_name`), the name is not added a second time.
        That alone would be the identifier, which is the value of the base
        data model's category: the model's category then ends with `_cm`, so
        that the two stay apart. `doubled` gives the value as it was before
        that rule."""
        if not ca_label:
            raise ValueError("ca_label is required")
        identifier = ca_label
        if cm_label and not doubled:
            head = _before_model_name(ca_label, cm_label)
            if head:
                ca_label = head

        translation = str.maketrans(
            {
                " ": "_",
                "-": "_",
                "/": "_",
                "(": "",
                ")": "",
                "'": "",
                '"': "",
                ".": "",
                ",": "",
                ":": "",
                ";": "",
                "&": "",
                "$": "",
                "#": "",
                "@": "",
                "!": "",
                "?": "",
                "%": "",
                "*": "",
            }
        )

        calculated_value = ca_label.translate(translation).lower()
        if cm_label:
            calculated_value += "_" + cm_label.translate(translation).lower()

        value = unicode_to_ascii(calculated_value)
        if cm_label and value == unicode_to_ascii(
            identifier.translate(translation).lower()
        ):
            value += "_cm"
        if len(value) > EVENT_CATEGORY_VALUE_MAX:
            # das stores 67 characters and answers 500 to more
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
            value = f"{value[: EVENT_CATEGORY_VALUE_MAX - 9]}_{digest}"
        return value

    @staticmethod
    def event_category_display(ca_identifier: str, cm_name: str | None = None) -> str:
        """The event category's name on the site: the identifier, then the
        configurable model's name. When the identifier already ends with the
        model's name, the name is shown once, after what the identifier has
        before it: "smart-rangers_2024" and "Rangers_2024" give "SMART
        Rangers_2024".

        das names two permission sets after a new category, the longer one
        "View <display> Event Geographic Permissions", and a permission set's
        name holds 80 characters: das answers 500 to a longer one. So a
        display of more than 46 characters is cut, and ends with four hex
        digits of the whole name so that two long names stay apart."""
        head = _before_model_name(ca_identifier, cm_name) if cm_name else None
        if head:
            head = "SMART" if head.lower() == "smart" else head
            display = f"{head} {cm_name}"
        else:
            display = f"{ca_identifier} {cm_name}" if cm_name else ca_identifier
        if len(display) <= EVENT_CATEGORY_DISPLAY_MAX:
            return display
        digest = hashlib.sha256(display.encode("utf-8")).hexdigest()[:4]
        kept = display[: EVENT_CATEGORY_DISPLAY_MAX - 6].rstrip()
        return f"{kept}… {digest}"

    @staticmethod
    def get_identifier_from_ca_label(ca_label: str | None = "") -> str:
        """Extract the bracketed identifier from a CA label.

        Expects a string like ``"Some Name [SONM]"`` and returns ``"SONM"``.
        Returns "" for None, empty, or unbracketed labels.
        """
        if not ca_label:
            logger.warning("Unable to get identifier from empty ca_label")
            return ""
        match = re.findall(r"\[(.*?)\]", ca_label)
        if match:
            return match[-1]
        logger.warning(f"Unable to get identifier from ca_label {ca_label}")
        return ""

    def _event_type_needs_update(
        self, event_type: EREventType | ERV2EventType, existing_er_event_type: dict
    ) -> bool:
        if event_type.is_active != existing_er_event_type.get("is_active"):
            logger.info(
                "needs-update %r: is_active new=%r existing=%r",
                event_type.value,
                event_type.is_active,
                existing_er_event_type.get("is_active"),
            )
            return True
        if event_type.display != existing_er_event_type.get("display"):
            logger.info(
                "needs-update %r: display new=%r existing=%r",
                event_type.value,
                event_type.display,
                existing_er_event_type.get("display"),
            )
            return True

        # v2 has top-level `readonly` and `category` fields outside the schema
        # blob. The schema comparison below won't catch differences in these,
        # so re-runs would never PATCH a drift in readonly or category.
        if self._event_type_version == "v2":
            new_readonly = bool(getattr(event_type, "readonly", False))
            existing_readonly = bool(existing_er_event_type.get("readonly", False))
            if new_readonly != existing_readonly:
                return True
            if event_type.category != existing_er_event_type.get("category"):
                return True
            if _geometry_type_differs(event_type, existing_er_event_type):
                logger.info(
                    "needs-update %r: geometry_type new=%r existing=%r",
                    event_type.value,
                    event_type.geometry_type,
                    existing_er_event_type.get("geometry_type"),
                )
                return True

        if event_type.is_active and event_type.event_schema:
            if self._event_type_version == "v2":
                new_schema = event_type.event_schema
                raw_existing = existing_er_event_type.get("schema") or {}
                if isinstance(raw_existing, str):
                    # ER returns v2 schemas as JSON-stringified blobs on GET
                    # (DRF serializes the JSONField as a string). Parse it
                    # so dict == dict comparison works.
                    try:
                        existing_schema = json.loads(raw_existing)
                    except (json.JSONDecodeError, TypeError):
                        logger.warning(
                            "Existing v2 schema for %r is a string that "
                            "doesn't parse as JSON; treating as empty. "
                            "First 200 chars: %r",
                            event_type.value,
                            raw_existing[:200],
                        )
                        existing_schema = {}
                elif isinstance(raw_existing, dict):
                    existing_schema = raw_existing
                else:
                    logger.warning(
                        "Existing v2 schema for %r came back as %s "
                        "(unexpected); treating as empty.",
                        event_type.value,
                        type(raw_existing).__name__,
                    )
                    existing_schema = {}
                if new_schema != existing_schema:
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.debug(
                            "v2 schema diff for %r: %s",
                            event_type.value,
                            _summarize_schema_diff(new_schema, existing_schema),
                        )
                    return True
            else:
                new_schema = json.loads(event_type.event_schema).get("schema")
                existing_schema = json.loads(
                    existing_er_event_type.get("schema", "{}")
                ).get("schema")
                if not er_event_type_schemas_equal(new_schema, existing_schema):
                    logger.info(
                        "v1 schema diff for %r — properties: %s; definition: %s",
                        event_type.value,
                        _summarize_value_diff(
                            (new_schema or {}).get("properties"),
                            (existing_schema or {}).get("properties"),
                        ),
                        _summarize_value_diff(
                            (new_schema or {}).get("definition"),
                            (existing_schema or {}).get("definition"),
                        ),
                    )
                    return True

        return False

    def _create_event_type(self, event_type: EREventType | ERV2EventType) -> str:
        """Create an event type; recover by patching on duplicate-value conflicts.

        ER enforces a unique constraint on `value` per tenant (across all
        categories). If our local view of existing event types missed one —
        e.g. because get_event_types didn't return everything — the POST will
        fail with a duplicate-key error. In that case, re-fetch and patch.

        Returns one of "created", "patched", "skipped", or "errored".
        """
        logger.info(
            "Creating ER event type %r (%s)",
            event_type.display,
            event_type.value,
            extra=dict(value=event_type.value, category=event_type.category),
        )
        try:
            _retry(
                self.er_client.post_event_type,
                event_type=event_type.dict(by_alias=True, exclude_none=True),
                version=self._event_type_version,
            )
            return "created"
        except Exception as e:
            if "duplicate key" in str(e) or "already exists" in str(e):
                if self._event_type_version == "v2":
                    logger.warning(
                        "Event type value %r already exists in this tenant "
                        "(possibly under v1). Skipping; run ER's "
                        "POST /api/v2.0/activity/eventtypes/migrate/ to "
                        "convert legacy v1 records before retrying.",
                        event_type.value,
                        extra=dict(value=event_type.value),
                    )
                    return "skipped"
                logger.warning(
                    "post_event_type hit existing record; patching instead",
                    extra=dict(value=event_type.value),
                )
                existing = self._find_existing_event_type(event_type.value)
                if existing is not None:
                    self._update_event_type(event_type, existing)
                    return "patched"

                # Not found in v1 records — the conflict may be with a v2
                # record. ER's value-uniqueness constraint spans v1+v2, so
                # the colliding record can live in either version.
                try:
                    other_records = self.er_client.get_event_types(
                        include_inactive=True,
                        include_schema=True,
                        version="v2",
                    )
                except Exception:
                    other_records = []
                if any(r.get("value") == event_type.value for r in other_records or []):
                    logger.warning(
                        "Event type value %r exists in this tenant as v2; "
                        "skipping the v1 push to avoid cross-version "
                        "corruption. Convert it via POST "
                        "/api/v2.0/activity/eventtypes/migrate/ before "
                        "retrying v1.",
                        event_type.value,
                        extra=dict(value=event_type.value),
                    )
                    return "skipped"
            logger.exception(
                "Error occurred during er_client.post_event_type",
                extra=dict(
                    event_type=event_type.dict(by_alias=True, exclude_none=True),
                    error=str(e),
                ),
            )
            return "errored"

    def _find_existing_event_type(self, value: str) -> dict | None:
        """Look up an event type by value, bypassing any cache.

        Used to recover from POST conflicts where the local cache of existing
        types is incomplete.
        """
        try:
            fresh = self.er_client.get_event_types(
                include_inactive=True,
                include_schema=True,
                version=self._event_type_version,
            )
        except Exception:
            logger.exception("Failed to refetch event types after conflict")
            return None
        if self._er_event_types_cache is not None:
            self._er_event_types_cache = fresh
        found = next((x for x in fresh if x.get("value") == value), None)
        if found is None:
            # ER's POST said the value already exists, but a fresh GET can't
            # find it — strong signal that get_event_types is paginated or
            # scoped (e.g. per-provider) and silently truncating results.
            logger.warning(
                "Conflict-value %r not found in fresh get_event_types "
                "response (got %s %s); patch fallback will not run",
                value,
                len(fresh) if isinstance(fresh, list) else "non-list",
                type(fresh).__name__,
            )
        return found

    def _update_event_type(
        self, event_type: EREventType | ERV2EventType, existing_er_event_type: dict
    ) -> None:
        logger.info(
            "Updating ER event type %r (%s)",
            event_type.display,
            event_type.value,
            extra=dict(value=event_type.value),
        )
        event_type.id = existing_er_event_type.get("id")
        try:
            _retry(
                self.er_client.patch_event_type,
                event_type=event_type.dict(by_alias=True, exclude_none=True),
                version=self._event_type_version,
            )
        except Exception as e:
            logger.exception(
                "Error occurred during er_client.patch_event_type",
                extra=dict(
                    event_type=event_type.dict(by_alias=True, exclude_none=True),
                    error=str(e),
                ),
            )

    def _existing_event_types(self) -> list:
        if self._er_event_types_cache is not None:
            return self._er_event_types_cache
        return self.er_client.get_event_types(
            include_inactive=True,
            include_schema=True,
            version=self._event_type_version,
        )

    @staticmethod
    def _category_of_existing(
        event_types, existing_event_types, *, prefix: str | None = None
    ) -> tuple:
        """(the category most of this set's event types are in on the site, how
        many of them the site has). The category is None when the site has
        none of them; ties go to the lowest value. A
        type is the set's when this push plans it or its value has the set's
        `prefix`: another area's push may have made types this one lacks."""
        planned = {et.value for et in event_types or []}
        counts: dict[str, int] = {}
        on_site = 0
        for e in existing_event_types or []:
            if not isinstance(e, dict):
                continue
            value = e.get("value")
            if value not in planned and not _has_set_prefix(value, prefix):
                continue
            on_site += 1
            value = _category_value(e.get("category"))
            if value:
                counts[value] = counts.get(value, 0) + 1
        if not counts:
            return None, on_site
        return min(counts, key=lambda c: (-counts[c], c)), on_site

    def create_or_update_er_event_types(
        self,
        *,
        event_category: dict | None = None,
        event_types: list[EREventType] | list[ERV2EventType] | None = None,
        existing_event_types: list | None = None,
    ) -> None:
        if existing_event_types is not None:
            source = "given"
        elif self._er_event_types_cache is not None:
            existing_event_types = self._er_event_types_cache
            source = "cache"
        else:
            existing_event_types = self.er_client.get_event_types(
                include_inactive=True,
                include_schema=True,
                version=self._event_type_version,
            )
            source = "fresh GET"
        logger.info(
            "%s %s existing %s event types for category %s",
            source,
            len(existing_event_types)
            if isinstance(existing_event_types, list)
            else f"non-list({type(existing_event_types).__name__})",
            self._event_type_version,
            event_category.get("value") if event_category else None,
        )

        # The SMART builder occasionally emits multiple distinct event types
        # that share the same `value` slug — different displays/schemas all
        # collapse to one ER row because `value` is unique per tenant. Without
        # deduping, we PATCH the row repeatedly in a single run and each
        # subsequent sync looks "dirty" again because whichever variant won
        # the last race doesn't match the first variant produced this run.
        # Pick the variant whose display matches the existing ER record (so
        # re-runs are idempotent); fall back to alphabetical for deterministic
        # behavior on fresh slugs. Surface every collision as a warning so the
        # underlying builder bug stays visible.
        groups: dict[str, list[EREventType | ERV2EventType]] = {}
        for et in event_types or []:
            groups.setdefault(et.value, []).append(et)
        existing_by_value: dict[str, dict] = {
            e["value"]: e
            for e in (existing_event_types or [])
            if isinstance(e, dict) and e.get("value")
        }
        deduped: dict[str, EREventType | ERV2EventType] = {}
        for value, variants in groups.items():
            if len(variants) == 1:
                deduped[value] = variants[0]
                continue
            existing = existing_by_value.get(value)
            chosen = None
            picker = "alphabetical"
            if existing is not None:
                chosen = next(
                    (v for v in variants if v.display == existing.get("display")),
                    None,
                )
                if chosen is not None:
                    picker = "matched existing ER display"
            if chosen is None:
                chosen = min(variants, key=lambda v: v.display)
            deduped[value] = chosen
            dropped = [v.display for v in variants if v is not chosen]
            logger.warning(
                "Builder emitted %d event types with duplicate value %r; "
                "keeping display=%r (%s), dropping displays=%s. "
                "Fix in build_earthranger_event_types or the CM XML.",
                len(variants),
                value,
                chosen.display,
                picker,
                dropped,
            )

        for event_type in deduped.values():
            try:
                event_type.category = event_category.get("value")
                logger.debug(
                    "Checking event type %r (%s)",
                    event_type.display,
                    event_type.value,
                )

                # Match on value alone — ER's unique constraint on event type
                # value is per tenant, not per (value, category). Trying to
                # POST a value that already exists under a different category
                # would 500 on the unique constraint.
                existing_er_event_type = next(
                    (
                        x
                        for x in existing_event_types
                        if x.get("value") == event_type.value
                    ),
                    None,
                )

                if existing_er_event_type and self.additive:
                    if existing_er_event_type.get("is_active") and not (
                        event_type.is_active
                    ):
                        # Another area keeps this type active; this one has it
                        # retired. Leave it, schema included.
                        self.datamodel_stats["event_types_unchanged"] += 1
                        continue
                    kept = _category_value(existing_er_event_type.get("category"))
                    if kept:
                        event_type.category = kept

                if not existing_er_event_type:
                    if self.sync_mode == "update-only":
                        self.datamodel_stats["event_types_skipped_by_mode"] += 1
                        continue
                    outcome = self._create_event_type(event_type)
                    if outcome == "created":
                        self.datamodel_stats["event_types_created"] += 1
                    elif outcome == "patched":
                        # Fell back to patch because of a duplicate-value race on v1.
                        self.datamodel_stats["event_types_updated"] += 1
                    elif outcome == "skipped":
                        self.datamodel_stats["event_types_skipped_by_conflict"] += 1
                    else:
                        self.datamodel_stats["event_types_errored"] += 1
                elif self._event_type_needs_update(event_type, existing_er_event_type):
                    if self._event_type_version == "v2":
                        self.datamodel_stats["event_type_differences"].append(
                            event_type_difference(event_type, existing_er_event_type)
                        )
                    if self.sync_mode == "create-only":
                        self.datamodel_stats["event_types_skipped_by_mode"] += 1
                        continue
                    self._update_event_type(event_type, existing_er_event_type)
                    self.datamodel_stats["event_types_updated"] += 1
                else:
                    logger.debug(
                        "Unchanged: %r (%s)",
                        event_type.display,
                        event_type.value,
                    )
                    self.datamodel_stats["event_types_unchanged"] += 1
            except Exception as e:
                self.datamodel_stats["event_types_errored"] += 1
                logger.exception(
                    "Unexpected error occurred while syncing event type",
                    extra=dict(
                        event_type=event_type.dict(by_alias=True, exclude_none=True),
                        error=str(e),
                    ),
                )

    # ──────────────────────────────────────────────
    # Flow 2: Event sync (EarthRanger -> SMART)
    # ──────────────────────────────────────────────

    def synchronize_er_events(self) -> None:
        """Retrieve events from EarthRanger and publish them for routing to SMART.

        Checkpoints state after each successfully published event so a crash
        mid-loop doesn't force re-processing of already-published events.
        """
        integration_id = self.config.earthranger.id

        i_state = self.state_store.get_last_poll(integration_id)

        event_last_poll_at = i_state.event_last_poll_at or datetime.now(
            tz=timezone.utc
        ) - timedelta(days=7)
        current_time = datetime.now(tz=timezone.utc)

        events = parse_obj_as(
            list[EREvent],
            self.er_client.get_events(updated_since=event_last_poll_at),
        )
        # Process in ascending updated_at order so per-event checkpointing
        # advances monotonically.
        events.sort(key=lambda e: e.updated_at)

        total = len(events)
        logger.info(
            f"Read {total} events from {self.config.earthranger.endpoint} (id={integration_id})"
        )
        published = 0
        skipped_patrol = 0

        for idx, event in enumerate(events, start=1):
            if total >= 20 and idx % max(1, total // 10) == 0:
                logger.info(
                    "Event sync progress: %d/%d (%.0f%%)",
                    idx,
                    total,
                    100 * idx / total,
                )
            with self.tracing.start_span(
                "gundi_er_smart_sync.process_event", kind="producer"
            ) as current_span:
                if not event.patrols:
                    event.integration_id = integration_id
                    event.device_id = event.id
                    if version.parse(self.smart_client.version) < version.parse(
                        "7.5.3"
                    ):
                        try:
                            self.update_event_with_smart_data(event=event)
                        except Exception as e:
                            error_msg = f"Error patching event {event.serial_number} ({event.id}) with smart_observation_uuid, event not processed: {e}"
                            current_span.set_attribute("error", error_msg)
                            current_span.add_event(
                                "gundi_er_smart_sync.error_updating_event"
                            )
                            logger.exception(
                                error_msg,
                                extra=dict(
                                    event_id=event.id,
                                    event_title=event.title,
                                    event_serial_number=event.serial_number,
                                ),
                            )
                    self._download_files_parallel(
                        event.files,
                        context="event",
                        context_extras=dict(
                            event_serial_number=event.serial_number,
                            event_id=event.id,
                        ),
                    )
                    logger.info(
                        f"Publishing observation for event {event.serial_number}",
                        extra=dict(
                            event_id=event.id,
                            event_title=event.title,
                            event_serial_number=event.serial_number,
                        ),
                    )
                    with self.tracing.start_span(
                        "gundi_api.send_event_to_routing", kind="producer"
                    ) as subspan:
                        tracing_context = json.dumps(
                            self.tracing.build_context_headers(),
                            default=str,
                        )
                        self.publisher.publish(
                            topic=self.observations_topic,
                            data=json.loads(event.json()),
                            extra={
                                "observation_type": StreamPrefixEnum.earthranger_event.value,
                                "gundi_version": "v1",
                                "tracing_context": tracing_context,
                            },
                        )
                        subspan.add_event("gundi_er_smart_sync.event_sent_to_routing")
                        i_state.event_last_poll_at = event.updated_at
                        self.state_store.set_last_poll(integration_id, i_state)
                        published += 1
                else:
                    current_span.set_attribute("is_patrol_event", True)
                    current_span.add_event(
                        "gundi_er_smart_sync.skipped_event_associated_to_patrol"
                    )
                    logger.info(
                        f"Skipping event {event.serial_number} because it is associated to a patrol"
                    )
                    skipped_patrol += 1

        # Final checkpoint advances the high-water mark past any patrol-only
        # events at the tail of the window so they aren't re-fetched next run.
        i_state.event_last_poll_at = current_time
        self.state_store.set_last_poll(integration_id, i_state)
        logger.info(
            "Event sync summary: %d read, %d published, %d skipped (patrol)",
            total,
            published,
            skipped_patrol,
        )

    def update_event_with_smart_data(self, event) -> None:
        """Add a SMART observation UUID to an ER event if it doesn't have one."""
        if not event.event_details.get("smart_observation_uuid"):
            smart_observation_uuid = uuid.uuid1()
            event.event_details["smart_observation_uuid"] = str(smart_observation_uuid)
            payload = dict(event_details=event.event_details)
            _retry(
                self.er_client.patch_event,
                event_id=str(event.id),
                payload=payload,
            )

    def _download_files_parallel(
        self,
        files: list,
        *,
        context: str,
        context_extras: dict,
        max_workers: int = 4,
    ) -> None:
        """Download a list of files concurrently, logging individual failures."""
        if not files:
            return
        with ThreadPoolExecutor(
            max_workers=min(max_workers, max(1, len(files)))
        ) as pool:
            futures = {pool.submit(self.process_file, file=f): f for f in files}
            for fut in as_completed(futures):
                f = futures[fut]
                try:
                    fut.result()
                except Exception as e:
                    logger.error(
                        f"Failed to download {context} file",
                        extra=dict(
                            **context_extras,
                            file_name=f.get("filename"),
                            error=str(e),
                        ),
                    )

    def process_file(self, file: dict) -> str | None:
        """Download a file from EarthRanger and upload it to file storage."""
        file_extension = pathlib.Path(file.get("filename")).suffix
        file_name = file.get("id") + file_extension

        if self.file_storage.check_exists(file_name=file_name):
            logger.debug(f"File already exists in storage: {file_name}")
            return None

        url = file.get("url")
        response = self.er_client.get_file(url)

        if not response.ok:
            raise RuntimeError(
                f"Failed to download file from {url}: {response.status_code} - {response.reason}"
            )

        uri = self.file_storage.upload(response.content, file_name)
        logger.info(f"Successfully uploaded file to storage: {uri}")
        return uri

    # ──────────────────────────────────────────────
    # Flow 3: Patrol sync (EarthRanger -> SMART)
    # ──────────────────────────────────────────────

    def synchronize_er_patrols(self) -> None:
        """Retrieve patrols from EarthRanger and publish them for routing to SMART."""
        integration_id = self.config.earthranger.id

        i_state = self.state_store.get_last_poll(integration_id)

        lower = i_state.patrol_last_poll_at or datetime.now(
            tz=timezone.utc
        ) - timedelta(days=7)
        upper = datetime.now(tz=timezone.utc)

        FILTER_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

        patrol_filter_spec = {
            "date_range": {
                "lower": lower.strftime(FILTER_DATETIME_FORMAT),
                "upper": upper.strftime(FILTER_DATETIME_FORMAT),
            }
        }
        patrols = parse_obj_as(
            list[ERPatrol],
            self.er_client.get_patrols(filter=json.dumps(patrol_filter_spec)),
        )
        logger.info(
            f"Read {len(patrols)} patrols from integration {self.config.earthranger.endpoint} (id={integration_id})",
            extra=dict(
                lower=lower.strftime(FILTER_DATETIME_FORMAT),
                upper=upper.strftime(FILTER_DATETIME_FORMAT),
            ),
        )

        if len(patrols) > 0:
            self.process_er_patrols(
                patrols=patrols,
                integration_id=integration_id,
                patrol_last_poll_at=lower,
                upper=upper,
            )

        i_state.patrol_last_poll_at = upper
        self.state_store.set_last_poll(integration_id, i_state)

    def _fetch_events_by_id(self, event_ids: list) -> dict[str, EREvent]:
        """Fetch full EREvents for the given ids in a single ER call.

        Falls back to per-id fetches if the batched call returns fewer events
        than expected, which can happen when the ER deployment doesn't accept
        comma-separated `event_ids` filtering.
        """
        if not event_ids:
            return {}

        unique_ids = list({str(eid) for eid in event_ids})
        try:
            events = parse_obj_as(
                list[EREvent],
                self.er_client.get_events(event_ids=",".join(unique_ids)),
            )
        except Exception:
            events = []

        by_id = {str(ev.id): ev for ev in events}
        missing = [eid for eid in unique_ids if eid not in by_id]
        for eid in missing:
            fallback = parse_obj_as(
                list[EREvent],
                self.er_client.get_events(event_ids=eid),
            )
            for ev in fallback:
                by_id[str(ev.id)] = ev
        return by_id

    @staticmethod
    def _patrol_skip_reason(patrol: ERPatrol) -> str | None:
        """Return a human-readable reason to skip the patrol, or None if it's valid.

        A patrol is skipped if any of its segments is missing required fields
        (start_location or leader). We skip the whole patrol because the
        downstream consumer expects a complete patrol object.
        """
        for segment in patrol.patrol_segments:
            if not segment.start_location:
                return "no_start_location"
            if not segment.leader:
                return "no_segment_leader"
        return None

    def process_er_patrols(
        self,
        *,
        patrols: list[ERPatrol] = None,
        integration_id: str = None,
        patrol_last_poll_at: datetime = None,
        upper: datetime = None,
    ) -> None:
        if not patrols:
            raise ValueError("patrols is required")
        if not integration_id:
            raise ValueError("integration_id is required")
        if not patrol_last_poll_at:
            raise ValueError("patrol_last_poll_at is required")
        if not upper:
            raise ValueError("upper is required")

        total = len(patrols)
        published = 0
        skipped = 0
        oversize = 0

        for idx, patrol in enumerate(patrols, start=1):
            if total >= 10 and idx % max(1, total // 10) == 0:
                logger.info(
                    "Patrol sync progress: %d/%d (%.0f%%)",
                    idx,
                    total,
                    100 * idx / total,
                )
            with self.tracing.start_span(
                "gundi_er_smart_sync.process_patrol", kind="producer"
            ) as current_span:
                logger.info(
                    "Beginning processing of ER patrol",
                    extra=dict(
                        patrol_id=patrol.id,
                        patrol_serial_num=patrol.serial_number,
                        patrol_title=patrol.title,
                    ),
                )
                patrol.integration_id = integration_id
                patrol.device_id = patrol.id

                extra_dict = dict(
                    patrol_id=patrol.id,
                    patrol_serial_num=patrol.serial_number,
                    patrol_title=patrol.title,
                )

                skip_reason = self._patrol_skip_reason(patrol)
                if skip_reason:
                    logger.info(
                        f"skipping processing, patrol contains {skip_reason}",
                        extra=extra_dict,
                    )
                    current_span.add_event(
                        f"gundi_er_smart_sync.skipped_patrol_{skip_reason}"
                    )
                    skipped += 1
                    continue

                events_updated_at = []
                updates = patrol.updates
                for seg in patrol.patrol_segments:
                    for update in seg.updates:
                        updates.append(update)
                    for event in seg.events:
                        events_updated_at.append(event.updated_at)
                max_update = max(events_updated_at + [u.time for u in updates])

                self._download_files_parallel(
                    patrol.files,
                    context="patrol",
                    context_extras=dict(
                        patrol_id=patrol.id,
                        patrol_serial_number=patrol.serial_number,
                    ),
                )

                segment_event_ids = [
                    seg_ev.id
                    for segment in patrol.patrol_segments
                    for seg_ev in segment.events
                ]
                events_by_id = self._fetch_events_by_id(segment_event_ids)

                all_event_files = []
                for segment in patrol.patrol_segments:
                    for segment_event in segment.events:
                        full = events_by_id.get(str(segment_event.id))
                        if not full:
                            continue
                        all_event_files.extend(full.files)
                        segment.event_details.append(full)
                self._download_files_parallel(
                    all_event_files,
                    context="event",
                    context_extras=dict(
                        patrol_id=patrol.id,
                        patrol_serial_number=patrol.serial_number,
                    ),
                )

                smart_needs_patch = version.parse(
                    self.smart_client.version
                ) < version.parse("7.5.3")
                for segment in patrol.patrol_segments:
                    if smart_needs_patch:
                        for event in segment.event_details:
                            try:
                                self.update_event_with_smart_data(event=event)
                            except Exception as e:
                                logger.exception(
                                    "Error patching event_type with smart_observation_uuid, event not processed",
                                    extra=dict(
                                        event_id=event.id,
                                        event_title=event.title,
                                        error=str(e),
                                    ),
                                )

                    segment.track_points = parse_obj_as(
                        list[ERObservation],
                        self.er_client.get_subject_observations(
                            subject_id=segment.leader.id,
                            start=patrol_last_poll_at,
                            end=upper,
                        ),
                    )

                    for track_point in segment.track_points:
                        track_point.observation_details = None

                if max_update < patrol_last_poll_at and not any(
                    len(seg.track_points) > 0 for seg in patrol.patrol_segments
                ):
                    logger.info(
                        "skipping processing, patrol doesn't have updates since last poll",
                        extra=extra_dict,
                    )
                    current_span.add_event(
                        "gundi_er_smart_sync.skipped_patrol_no_updates"
                    )
                    skipped += 1
                    continue

                logger.info(
                    "Publishing observation for ER Patrol",
                    extra=extra_dict,
                )
                with self.tracing.start_span(
                    "gundi_api.send_patrol_to_routing", kind="producer"
                ) as subspan:
                    tracing_context = json.dumps(
                        self.tracing.build_context_headers(),
                        default=str,
                    )

                    patrol_data = json.loads(patrol.json())

                    serialized_json = json.dumps(patrol_data)
                    message_size_bytes = len(serialized_json.encode("utf-8"))
                    message_size_mb = message_size_bytes / (1024 * 1024)

                    logger.info(
                        f"Patrol message size: {message_size_bytes:,} bytes ({message_size_mb:.2f} MB)",
                        extra={
                            "patrol_id": patrol.id,
                            "patrol_serial_number": patrol.serial_number,
                            "message_size_bytes": message_size_bytes,
                            "message_size_mb": round(message_size_mb, 2),
                        },
                    )

                    try:
                        self.publisher.publish(
                            topic=self.observations_topic,
                            data=patrol_data,
                            extra={
                                "observation_type": StreamPrefixEnum.earthranger_patrol.value,
                                "gundi_version": "v1",
                                "tracing_context": tracing_context,
                            },
                        )
                        subspan.add_event("gundi_er_smart_sync.patrol_sent_to_routing")
                        published += 1
                    except Exception as e:
                        if not _is_message_too_large(e):
                            # Any other publish failure must not look like a
                            # success: re-raise so the caller leaves
                            # patrol_last_poll_at alone and the next run
                            # retries this window.
                            logger.error(
                                "Publishing patrol %s (%s) failed; aborting this "
                                "run's patrol window, it will be retried next run",
                                patrol.id,
                                patrol.serial_number,
                                extra={
                                    "patrol_id": patrol.id,
                                    "patrol_serial_number": patrol.serial_number,
                                },
                            )
                            raise
                        logger.exception(
                            f"Patrol {patrol.id} ({patrol.serial_number}) message too large to publish. Will skip it and continue with next patrol.",
                            extra={
                                "patrol_id": patrol.id,
                                "patrol_serial_number": patrol.serial_number,
                                "message_size_bytes": message_size_bytes,
                                "message_size_mb": round(message_size_mb, 2),
                            },
                        )
                        current_span.add_event(
                            "gundi_er_smart_sync.patrol_message_too_large"
                        )
                        oversize += 1

        logger.info(
            "Patrol sync summary: %d read, %d published, %d skipped, %d oversized",
            total,
            published,
            skipped,
            oversize,
        )

    # ──────────────────────────────────────────────
    # Patrol datamodel sync
    # ──────────────────────────────────────────────

    def sync_patrol_datamodel(self) -> None:
        """Synchronize SMART patrol subjects (team members) to EarthRanger."""
        ca_uuids = self.config.smart.ca_uuids
        if not ca_uuids:
            raise ValueError("No conservation areas configured for this integration")
        smart_ca_uuid = ca_uuids[0]
        ca = self.smart_client.get_conservation_area(ca_uuid=smart_ca_uuid)

        patrol_data_model = self.smart_client.download_patrolmodel(
            ca_uuid=smart_ca_uuid
        )
        patrol_subjects = get_subjects_from_patrol_data_model(
            pm=patrol_data_model, ca_uuid=smart_ca_uuid
        )

        existing_subjects = parse_obj_as(list[ERSubject], self.er_client.get_subjects())
        for subject in patrol_subjects:
            smart_member_id = subject.additional.get("smart_member_id")
            existing_subject_match = next(
                (
                    ex_subject
                    for ex_subject in existing_subjects
                    if ex_subject.additional.get("smart_member_id") == smart_member_id
                ),
                None,
            )

            if existing_subject_match:
                subject.id = existing_subject_match.id
                if not er_subjects_equal(subject, existing_subject_match):
                    logger.info(
                        "Subject differs from existing but updates are not implemented",
                        extra=dict(
                            smart_member_id=smart_member_id,
                            subject_name=subject.name,
                        ),
                    )
            else:
                try:
                    ca_identifier = self.get_identifier_from_ca_label(ca.label)
                    if ca_identifier:
                        subject.name = f"{subject.name} ({ca_identifier})"
                    _retry(
                        self.er_client.post_subject,
                        subject=subject.dict(exclude_none=True),
                    )
                except Exception as e:
                    logger.exception(
                        "Error occurred while attempting to create ER subject",
                        extra=dict(
                            subject=subject.dict(exclude_none=True),
                            error=str(e),
                        ),
                    )
