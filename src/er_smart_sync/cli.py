import logging
import re
import sys

import click
import yaml

from .bundle import BundleError, load_bundle
from .choices import build_choice_sets, upsert_choices
from .config import (
    EarthRangerConfig,
    SmartConnectConfig,
    SyncConfig,
    load_patrol_tool_config,
)
from .defaults import DryRunERClient, JsonFileStateStore, NullPublisher
from .er_patrol_api import ERPatrolAPI
from .er_to_er import EventTypeNotFound, TargetCategoryMissing, copy_event_type
from .patrol_datamodel import (
    format_summary,
    render_checklist,
    run_patrol_datamodel,
    write_run_record,
)
from .preflight import render_json, render_text, run_preflight
from .synchronizer import ERSmartSynchronizer
from .utils import describe_unresolved_language

logger = logging.getLogger(__name__)

# Default cm_uuid used when --cm-from-file is given but --cm-uuid is not.
# The on-server cm_uuid isn't always known in the file-based flow, but
# build_event_types stitches it into the event-type `value`. The zero UUID
# makes the resulting value stable and obviously-synthetic.
#
# When a SMART CA needs multiple configurable models loaded into the same
# ER site, the user must pass --cm-uuid <uuid> for each run so the generated
# event-type values don't collide.
_DEFAULT_FILE_CM_UUID = "00000000-0000-0000-0000-000000000000"

# Synthetic CA UUID used for file-based syncs (no real CA UUID is known when
# loading from a local XML file). Must be the same string in every file-based
# code path so inspect-datamodel previews match what `datamodel --from-file`
# would actually POST — the event-type value prefix and Choice.field hashes
# both depend on this UUID.
_FILE_BASED_CA_UUID = "smart-ca-import"

_CA_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_-]{2,30}$")


def _validate_ca_identifier(ctx, param, value):
    """Click callback: enforce 2-30 chars (alphanumeric, hyphen, underscore)."""
    if value is None:
        return None
    if not _CA_IDENTIFIER_RE.match(value):
        raise click.BadParameter(
            f"{value!r}: must be 2-30 characters (A-Z, a-z, 0-9, hyphen, underscore)"
        )
    return value


def _resolve_cm_uuid(cm_uuid: str | None) -> str:
    """Return the user-provided cm_uuid or the synthetic zero UUID."""
    import uuid as _uuid

    if not cm_uuid:
        return _DEFAULT_FILE_CM_UUID
    try:
        _uuid.UUID(cm_uuid)
    except ValueError as e:
        raise click.UsageError(
            f"--cm-uuid must be a valid UUID, got {cm_uuid!r}"
        ) from e
    return cm_uuid


_DEFAULT_NETWORK_TIMEOUT_SECONDS = 600.0


def _set_network_timeout(seconds: float | None) -> None:
    """Bound every TCP read/connect so a stalled ER request can't hang the run.

    ERClient (sync) doesn't expose a constructor-level network timeout; it
    sends with ``requests`` and no ``timeout=``. requests turns a missing
    timeout into an explicit unlimited one, which overrides
    ``socket.setdefaulttimeout``: a server that accepts a request and never
    answers would hang the run forever (one import on staging hung for 17
    hours). So ``requests.adapters.HTTPAdapter.send`` is wrapped to give a
    request without a timeout this one, process-wide; that covers ERClient's
    session and its module-level ``requests.post`` for files, and callers that
    pass their own timeout keep it. The socket default stays as a floor for
    anything that bypasses requests. On a timeout ``requests`` raises and our
    ``_retry`` wrapper kicks in.

    Notes:
    - Default ceiling is ``_DEFAULT_NETWORK_TIMEOUT_SECONDS`` (10 minutes).
      That's deliberately higher than SmartClient's own ``read_timeout=300``
      so SMART's library-level timeout fires first on slow SMART calls.
    - Pass ``None`` (e.g. via ``--network-timeout 0``) to skip the override
      entirely and rely on each library's own timeouts.
    """
    if seconds is None or seconds <= 0:
        return
    import socket

    import requests.adapters

    socket.setdefaulttimeout(seconds)
    adapter = requests.adapters.HTTPAdapter
    # a second call replaces the wrapper, never stacks one
    send = getattr(adapter.send, "_unbounded", adapter.send)

    def bounded(self, request, *args, timeout=None, **kwargs):
        if timeout is None:
            timeout = seconds
        return send(self, request, *args, timeout=timeout, **kwargs)

    bounded._unbounded = send
    adapter.send = bounded


def _setup_logging(verbose: bool) -> None:
    """Configure logging.

    -v enables DEBUG output for our own package (you see every event type
    that's checked, every published message, every state checkpoint) while
    keeping noisy underlying libraries (requests, urllib3, smartconnect's
    auth chatter) at WARNING so the output stays readable.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if verbose:
        logging.getLogger("er_smart_sync").setLevel(logging.DEBUG)
        for noisy in ("urllib3", "requests", "smartconnect", "ERClient"):
            logging.getLogger(noisy).setLevel(logging.WARNING)


def _load_config_from_file(path: str, *, require_er: bool = True) -> SyncConfig:
    with open(path) as f:
        data = yaml.safe_load(f)
    if not require_er:
        # A command that never reaches EarthRanger reads the file without an
        # earthranger block, or with one that has no id or endpoint (GH #55).
        data = dict(data or {})
        er = dict(data.get("earthranger") or {})
        er.setdefault("id", "cli")
        er.setdefault("endpoint", "")
        data["earthranger"] = er
    return SyncConfig(**data)


@click.group()
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging.")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Log intended writes without sending them to ER or the message broker.",
)
@click.option(
    "--network-timeout",
    type=float,
    default=None,
    envvar="ER_SMART_SYNC_NETWORK_TIMEOUT",
    help=(
        "Process-wide ceiling (seconds) on blocking socket operations. "
        "Affects every HTTP request in the process (ER, SMART, anything else). "
        "Default 600s. Pass 0 to disable and rely on each library's own timeouts. "
        "Also configurable via the ER_SMART_SYNC_NETWORK_TIMEOUT env var."
    ),
)
@click.pass_context
def main(ctx, verbose, dry_run, network_timeout):
    """Synchronize SMART Connect data models, events, and patrols with EarthRanger."""
    _setup_logging(verbose)
    timeout = (
        network_timeout
        if network_timeout is not None
        else _DEFAULT_NETWORK_TIMEOUT_SECONDS
    )
    _set_network_timeout(timeout)
    ctx.ensure_object(dict)
    ctx.obj["dry_run"] = dry_run


def _make_synchronizer(
    config: SyncConfig, *, ctx, **synchronizer_kwargs
) -> ERSmartSynchronizer:
    """Construct an ERSmartSynchronizer honoring the --dry-run flag.

    When dry-run is set, wrap the real ERClient with DryRunERClient so writes
    are logged but never executed, and force NullPublisher so messages don't
    leave the machine.
    """
    dry_run = bool(ctx.obj.get("dry_run")) if ctx.obj else False
    sync = ERSmartSynchronizer(config=config, **synchronizer_kwargs)
    if dry_run:
        sync.er_client = DryRunERClient(sync.er_client)
        sync.publisher = NullPublisher()
        click.echo(
            "Dry run mode: no writes will be sent to ER or to the broker.", err=True
        )
    return sync


def _make_er_client(*, endpoint, token, username, password):
    """Construct a bare ERClient for one ER site (used by copy-event-type)."""
    from erclient import ERClient

    from .config import normalize_er_endpoint

    return ERClient(
        service_root=normalize_er_endpoint(endpoint),
        username=username,
        password=password,
        token=token,
        client_id="das_web_client",
    )


# ── Shared options ──────────────────────────────────────────────


def smart_options(f):
    """SMART Connect connection options."""
    f = click.option("--smart-api", help="SMART Connect API URL")(f)
    f = click.option("--smart-username", help="SMART Connect username")(f)
    f = click.option("--smart-password", help="SMART Connect password")(f)
    f = click.option(
        "--smart-version",
        default=None,
        help=(
            "SMART Connect server version. Defaults to smart.version from "
            "--config, or '7.0' when neither is set."
        ),
    )(f)
    f = click.option(
        "--smart-language",
        default=None,
        help=(
            "Language code for resolving SMART display names. Defaults to "
            "smart.use_language_code from --config, or 'en' when neither "
            "is set."
        ),
    )(f)
    return f


def er_options(f):
    """EarthRanger connection options."""
    f = click.option(
        "--er-endpoint",
        help=(
            "EarthRanger site: bare domain (site.pamdas.org), scheme + host, "
            "or the full /api/v1.0 service root."
        ),
    )(f)
    f = click.option("--er-token", help="EarthRanger API token")(f)
    f = click.option("--er-username", default="", help="EarthRanger username")(f)
    f = click.option("--er-password", default="", help="EarthRanger password")(f)
    f = click.option(
        "--er-id", default="cli", help="Integration ID for state tracking"
    )(f)
    return f


def _build_config(
    *,
    config_file=None,
    smart_api=None,
    smart_username=None,
    smart_password=None,
    smart_version=None,
    smart_language=None,
    er_endpoint=None,
    er_token=None,
    er_username="",
    er_password="",
    er_id="cli",
    smart_ca_uuids=None,
    require_er=True,
) -> SyncConfig:
    """Resolve the configuration from --config or from the flags.

    `require_er=False` is for the commands that never reach EarthRanger
    (inspect-datamodel, list-cas): the endpoint and the credentials may be
    absent, and the other earthranger settings keep their defaults.
    """
    if config_file:
        config = _load_config_from_file(config_file, require_er=require_er)
        # An explicit flag wins over the file; otherwise the file's value
        # stands. Callers must read the resolved value off `config` rather
        # than off the flag, or a config-only setting is silently dropped
        # (GH #13).
        if smart_language is not None:
            config.smart.use_language_code = smart_language
        if smart_version is not None:
            config.smart.version = smart_version
    else:
        if require_er:
            if not er_endpoint:
                raise click.UsageError(
                    "Either --config or --er-endpoint is required."
                )
            if not er_token and not (er_username and er_password):
                raise click.UsageError(
                    "EarthRanger auth requires either --er-token or both "
                    "--er-username and --er-password."
                )
        config = SyncConfig(
            smart=SmartConnectConfig(
                endpoint=smart_api or "",
                login=smart_username or "",
                password=smart_password or "",
                version=smart_version or "7.0",
                use_language_code=smart_language or "en",
                ca_uuids=list(smart_ca_uuids) if smart_ca_uuids else [],
            ),
            earthranger=EarthRangerConfig(
                id=er_id,
                endpoint=er_endpoint or "",
                token=er_token or "",
                login=er_username,
                password=er_password,
            ),
        )

    if require_er:
        _validate_config(config)
    return config


def _print_datamodel_summary(sync: ERSmartSynchronizer) -> None:
    """Pretty-print the datamodel sync stats to stdout."""
    stats = sync.datamodel_stats
    click.echo("")
    click.echo("Datamodel sync summary:")
    for k, v in stats.items():
        # a list (event_type_differences) is summarised by its length
        click.echo(f"  {k.replace('_', ' ')}: {len(v) if isinstance(v, list) else v}")


def _validate_config(config: SyncConfig) -> None:
    er = config.earthranger
    if not er.endpoint:
        raise click.UsageError("earthranger.endpoint is required")
    if not er.token and not (er.login and er.password):
        raise click.UsageError(
            "earthranger requires a token, or both login and password"
        )


# ── datamodel subcommand ────────────────────────────────────────


@main.command()
@click.option(
    "--config", "config_file", type=click.Path(exists=True), help="YAML config file"
)
@smart_options
@er_options
@click.option(
    "--smart-ca-uuid", multiple=True, help="Conservation area UUID(s) to sync"
)
@click.option(
    "--from-file",
    "datamodel_file",
    type=click.Path(exists=True),
    help="Load data model from local XML file instead of SMART API",
)
@click.option(
    "--cm-from-file",
    "cm_file",
    type=click.Path(exists=True),
    help="Load configurable model from local XML file (used with --from-file)",
)
@click.option(
    "--cm-uuid",
    "cm_uuid",
    default=None,
    help="Configurable-model UUID. Required when loading multiple CMs for the same"
    " SMART CA to avoid event-type collisions. Defaults to zero UUID.",
)
@click.option(
    "--include-base-datamodel",
    is_flag=True,
    default=False,
    help=(
        "Also push the base data model as its own ER event category, "
        "in addition to the configurable model. No effect unless "
        "--cm-from-file is given."
    ),
)
@click.option(
    "--ca-identifier",
    "ca_identifier",
    default=None,
    callback=_validate_ca_identifier,
    help=(
        "Short code (2-30 chars; letters, digits, hyphens, underscores) used "
        "as the ER event-category identifier. Required when --from-file is "
        "used. Ignored when syncing from the SMART API (the identifier is "
        "extracted from the CA label in that case)."
    ),
)
@click.option(
    "--mode",
    type=click.Choice(["both", "create-only", "update-only"]),
    default="both",
    help="Restrict to create-only, update-only, or both (default).",
)
@click.option(
    "--event-type-version",
    type=click.Choice(["v1", "v2"]),
    default=None,
    help="EarthRanger event-type API version. Overrides --config or the default (v2).",
)
@click.option(
    "--cm-variant-mode",
    type=click.Choice(["split", "consolidate"]),
    default=None,
    help=(
        "How to map CM variant groups (categories sharing an hkeyPath) to "
        "ER event types: 'split' (one per variant, default) or 'consolidate' "
        "(one event type + variant selector + conditional sections). v2 only."
    ),
)
@click.option(
    "--skip-choices",
    "skip_choices",
    is_flag=True,
    default=False,
    help=(
        "Skip the choices upsert phase (v2 only). "
        "Use if you've already run `er-smart-sync choices` separately."
    ),
)
@click.option(
    "--additive",
    "additive",
    is_flag=True,
    default=False,
    help=(
        "With --from-file: only add to the event types and choices on the "
        "site. No option or event type is deactivated, an existing event "
        "type keeps its category, and new ones join the category the others "
        "are in. For several conservation areas that share one data model "
        "on one site."
    ),
)
@click.option(
    "--no-migrate-legacy-v1",
    "no_migrate_legacy_v1",
    is_flag=True,
    default=False,
    help=(
        "Do not convert colliding v1 event types via ER's migrate endpoint "
        "before pushing (v2 only). Default: migrate them."
    ),
)
@click.option(
    "--bundle",
    "bundle_dir",
    type=click.Path(exists=True, file_okay=False),
    default=None,
    help=(
        "smart-able migration bundle. Parent or inactive SMART categories its "
        "observations use also get an event type, created inactive, so "
        "import-patrols can import those observations (v2 only)."
    ),
)
@click.pass_context
def datamodel(
    ctx,
    config_file,
    smart_api,
    smart_username,
    smart_password,
    smart_version,
    smart_language,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_ca_uuid,
    datamodel_file,
    cm_file,
    cm_uuid,
    include_base_datamodel,
    ca_identifier,
    mode,
    event_type_version,
    cm_variant_mode,
    skip_choices,
    additive,
    no_migrate_legacy_v1,
    bundle_dir,
):
    """Sync SMART data models to EarthRanger as event categories/types."""
    config = _build_config(
        config_file=config_file,
        smart_api=smart_api,
        smart_username=smart_username,
        smart_password=smart_password,
        smart_version=smart_version,
        smart_language=smart_language,
        er_endpoint=er_endpoint,
        er_token=er_token,
        er_username=er_username,
        er_password=er_password,
        er_id=er_id,
        smart_ca_uuids=smart_ca_uuid,
    )

    if event_type_version:
        config.earthranger.event_type_version = event_type_version

    if cm_variant_mode:
        config.earthranger.cm_variant_mode = cm_variant_mode
    if no_migrate_legacy_v1:
        config.earthranger.migrate_legacy_v1 = False

    observed_categories: set = set()
    if bundle_dir:
        if config.earthranger.event_type_version != "v2":
            raise click.UsageError("--bundle needs v2 event types")
        try:
            observed_categories = load_bundle(bundle_dir).observed_category_hkeys()
        except BundleError as e:
            raise click.UsageError(f"--bundle: {e}") from None

    if cm_file and not datamodel_file:
        raise click.UsageError("--cm-from-file requires --from-file")
    if additive and not datamodel_file:
        raise click.UsageError("--additive requires --from-file")
    if cm_uuid and not cm_file:
        raise click.UsageError("--cm-uuid requires --cm-from-file")
    if include_base_datamodel and not cm_file:
        raise click.UsageError(
            "--include-base-datamodel only makes sense with --cm-from-file "
            "(without a configurable model, the base data model is always pushed)"
        )
    # Validate the UUID up front so a bad value fails fast, before we touch
    # any XML files.
    if cm_file:
        _resolve_cm_uuid(cm_uuid)

    if datamodel_file:
        # File-based sync: load XML, push directly to ER
        if not ca_identifier:
            raise click.UsageError(
                "--ca-identifier is required when --from-file is used"
            )

        sync = _make_synchronizer(config, ctx=ctx)
        from .datamodel_push import PushArgumentError, push_datamodel_files

        try:
            sync.datamodel_stats = push_datamodel_files(
                None,
                synchronizer=sync,
                endpoint=config.earthranger.endpoint,
                datamodel_file=datamodel_file,
                ca_identifier=ca_identifier,
                cm_file=cm_file,
                cm_uuid=cm_uuid,
                include_base_datamodel=include_base_datamodel,
                language=config.smart.use_language_code,
                bundle_dir=bundle_dir,
                event_type_version=config.earthranger.event_type_version,
                mode=mode,
                skip_choices=skip_choices,
                additive=additive,
            )
        except (
            PushArgumentError
        ) as e:  # only the argument checks; a failure mid-push keeps its traceback
            raise click.UsageError(str(e)) from None
    else:
        # API-based sync: fetch from SMART Connect
        if not smart_api:
            raise click.UsageError(
                "Either --from-file or --smart-api (with credentials) is required."
            )
        if ca_identifier:
            logger.warning(
                "--ca-identifier %r ignored: identifier will be extracted "
                "from the conservation-area label fetched from the SMART API.",
                ca_identifier,
            )
        sync = _make_synchronizer(config, ctx=ctx)
        sync.sync_mode = mode
        sync.skip_choices = skip_choices
        sync.observed_categories = observed_categories
        sync.synchronize_datamodel()

    _print_datamodel_summary(sync)


# ── choices subcommand ─────────────────────────────────────────


@main.command()
@click.option(
    "--config", "config_file", type=click.Path(exists=True), help="YAML config file"
)
@smart_options
@er_options
@click.option(
    "--smart-ca-uuid", multiple=True, help="Conservation area UUID(s) to sync"
)
@click.option(
    "--from-file",
    "datamodel_file",
    type=click.Path(exists=True),
    help="Load data model from local XML file instead of SMART API",
)
@click.option(
    "--cm-from-file",
    "cm_file",
    type=click.Path(exists=True),
    help="Load configurable model from local XML file (used with --from-file)",
)
@click.option(
    "--cm-uuid",
    "cm_uuid",
    default=None,
    help="Configurable-model UUID. Defaults to the zero UUID.",
)
@click.option(
    "--cm-variant-mode",
    type=click.Choice(["split", "consolidate"]),
    default=None,
    help=(
        "How to map CM variant groups (categories sharing an hkeyPath) to "
        "ER event types: 'split' (one per variant, default) or 'consolidate' "
        "(one event type + variant selector + conditional sections). v2 only."
    ),
)
@click.pass_context
def choices(
    ctx,
    config_file,
    smart_api,
    smart_username,
    smart_password,
    smart_version,
    smart_language,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_ca_uuid,
    datamodel_file,
    cm_file,
    cm_uuid,
    cm_variant_mode,
):
    """Upsert SMART option sets as EarthRanger Choice records.

    Required before pushing v2 event types; v2 event-type schemas reference
    choices via $ref, and the referenced records must exist first.

    **Currently only --from-file is supported.** The SMART API flags
    (--smart-api / --smart-username / --smart-password / --smart-version /
    --smart-ca-uuid) are accepted on the command line for symmetry with
    other subcommands but are not used by `choices`; --smart-language is
    consulted for parsing the XML file.
    """
    # Fail fast before doing any config work or constructing clients. The
    # SMART API flags advertised by `@smart_options` aren't wired into this
    # subcommand yet — being explicit avoids a confusing late error.
    if not datamodel_file:
        raise click.UsageError(
            "The `choices` subcommand currently requires --from-file. "
            "API-based choices sync (via --smart-api/--smart-ca-uuid) is "
            "not yet implemented; the SMART API flags are accepted but "
            "ignored. Use --from-file with --cm-from-file for now."
        )
    if cm_file and not datamodel_file:
        raise click.UsageError("--cm-from-file requires --from-file")
    if cm_uuid and not cm_file:
        raise click.UsageError("--cm-uuid requires --cm-from-file")
    if smart_api or smart_username or smart_password or smart_ca_uuid:
        logger.warning(
            "SMART API flags (--smart-api, --smart-username, --smart-password, "
            "--smart-ca-uuid) are not used by `choices` and will be ignored. "
            "Only --smart-language is consulted for file parsing."
        )

    config = _build_config(
        config_file=config_file,
        smart_api=smart_api,
        smart_username=smart_username,
        smart_password=smart_password,
        smart_version=smart_version,
        smart_language=smart_language,
        er_endpoint=er_endpoint,
        er_token=er_token,
        er_username=er_username,
        er_password=er_password,
        er_id=er_id,
        smart_ca_uuids=smart_ca_uuid,
    )

    resolved_cm_uuid = _resolve_cm_uuid(cm_uuid) if cm_file else None

    sync = _make_synchronizer(config, ctx=ctx)

    from smartconnect import ConfigurableDataModel, SmartClient

    sclient = SmartClient(
        api="https://tempuri.org/",
        username="",
        password="",
        use_language_code=config.smart.use_language_code,
    )
    dm = sclient.load_datamodel(filename=datamodel_file)
    cm = None
    if cm_file:
        cm = ConfigurableDataModel(
            use_language_code=config.smart.use_language_code,
            cm_uuid=resolved_cm_uuid,
        )
        with open(cm_file) as f:
            cm.load(f.read())

    if warning := describe_unresolved_language(
        config.smart.use_language_code, [dm, cm]
    ):
        click.echo(f"WARNING: {warning}", err=True)

    choice_sets = build_choice_sets(
        dm=dm.export_as_dict(),
        cm=cm.export_as_dict() if cm else None,
        ca_uuid=_FILE_BASED_CA_UUID,
        cm_variant_mode=cm_variant_mode or config.earthranger.cm_variant_mode,
    )

    stats = upsert_choices(er_client=sync.er_client, choice_sets=choice_sets)
    click.echo(
        f"Choices: created={stats.created} updated={stats.updated} "
        f"unchanged={stats.unchanged} deactivated={stats.deactivated} "
        f"errored={stats.errored}"
    )
    if stats.errored > 0:
        raise click.ClickException(f"{stats.errored} choice operations failed")


# ── events subcommand ───────────────────────────────────────────


@main.command()
@click.option(
    "--config", "config_file", type=click.Path(exists=True), help="YAML config file"
)
@smart_options
@er_options
@click.option("--smart-ca-uuid", multiple=True, help="Conservation area UUID(s)")
@click.option("--topic", default="", help="Pub/Sub topic for publishing events")
@click.option(
    "--state-file", default="/tmp/er-smart-sync-state.json", help="Path to state file"
)
@click.pass_context
def events(
    ctx,
    config_file,
    smart_api,
    smart_username,
    smart_password,
    smart_version,
    smart_language,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_ca_uuid,
    topic,
    state_file,
):
    """Sync EarthRanger events to SMART Connect."""
    config = _build_config(
        config_file=config_file,
        smart_api=smart_api,
        smart_username=smart_username,
        smart_password=smart_password,
        smart_version=smart_version,
        smart_language=smart_language,
        er_endpoint=er_endpoint,
        er_token=er_token,
        er_username=er_username,
        er_password=er_password,
        er_id=er_id,
        smart_ca_uuids=smart_ca_uuid,
    )

    sync = _make_synchronizer(
        config,
        ctx=ctx,
        state_store=JsonFileStateStore(path=state_file),
        observations_topic=topic,
    )
    sync.synchronize_er_events()


# ── patrols subcommand ──────────────────────────────────────────


@main.command()
@click.option(
    "--config", "config_file", type=click.Path(exists=True), help="YAML config file"
)
@smart_options
@er_options
@click.option("--smart-ca-uuid", multiple=True, help="Conservation area UUID(s)")
@click.option("--topic", default="", help="Pub/Sub topic for publishing patrols")
@click.option(
    "--state-file", default="/tmp/er-smart-sync-state.json", help="Path to state file"
)
@click.pass_context
def patrols(
    ctx,
    config_file,
    smart_api,
    smart_username,
    smart_password,
    smart_version,
    smart_language,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_ca_uuid,
    topic,
    state_file,
):
    """Sync EarthRanger patrols to SMART Connect."""
    config = _build_config(
        config_file=config_file,
        smart_api=smart_api,
        smart_username=smart_username,
        smart_password=smart_password,
        smart_version=smart_version,
        smart_language=smart_language,
        er_endpoint=er_endpoint,
        er_token=er_token,
        er_username=er_username,
        er_password=er_password,
        er_id=er_id,
        smart_ca_uuids=smart_ca_uuid,
    )

    sync = _make_synchronizer(
        config,
        ctx=ctx,
        state_store=JsonFileStateStore(path=state_file),
        observations_topic=topic,
    )
    sync.synchronize_er_patrols()


# ── patrol-datamodel subcommand (bundle → ER patrol configuration) ────


def _resolve_bundle_options(
    config_file,
    bundle,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_language,
    timezone,
):
    """Merge --config with the flags for the bundle-driven subcommands; flags win."""
    cfg = load_patrol_tool_config(config_file) if config_file else None
    bundle_path = bundle or (cfg.bundle.path if cfg and cfg.bundle else None)
    if not bundle_path:
        raise click.UsageError("--bundle DIR (or bundle.path in --config) is required")
    # each flag given overrides just its own setting in the config's earthranger
    # block; --er-id only when it differs from its "cli" default
    flags = {
        "endpoint": er_endpoint,
        "token": er_token,
        "login": er_username,
        "password": er_password,
        "id": er_id if er_id != "cli" else None,
    }
    overrides = {k: v for k, v in flags.items() if v}
    if cfg:
        er = EarthRangerConfig(**{**cfg.earthranger.dict(), **overrides})
    else:
        if not er_endpoint:
            raise click.UsageError(
                "--er-endpoint (or an earthranger block in --config) is required"
            )
        er = EarthRangerConfig(**{"id": er_id, **overrides})
    language = smart_language or (cfg.language if cfg else None)
    tz = timezone or (cfg.timezone if cfg else None)
    return bundle_path, er, language, tz


def _check_bundle_timezone(bundle, timezone: str | None) -> None:
    """The importer never reinterprets timestamps: a configured zone must match
    the bundle's."""
    name = bundle.manifest.timezone.get("name")
    source = bundle.manifest.timezone.get("source")
    ca_id = bundle.manifest.conservation_area.get("id", "")
    if timezone and timezone != name:
        raise click.ClickException(
            f"timezone {timezone!r} is configured but the bundle was written "
            f"for {name!r} ({source}). Re-export it with the right zone: "
            f"SMART_ABLE_TIMEZONE={timezone} ./smart-able export {ca_id}"
        )
    if not timezone and source == "inferred":
        click.echo(
            f"warning: the bundle's timezone {name} was inferred from waypoint "
            f"positions; set smart.timezone (or --timezone) to {name} to confirm it, "
            "or re-export "
            "with SMART_ABLE_TIMEZONE set.",
            err=True,
        )


@main.command("patrol-datamodel")
@click.option(
    "--config",
    "config_file",
    type=click.Path(exists=True),
    help=(
        "YAML config file (earthranger block, optional bundle.path, "
        "smart.use_language_code, smart.timezone)"
    ),
)
@click.option(
    "--bundle",
    "bundle_dir",
    type=click.Path(file_okay=False),
    help="smart-able migration bundle directory (holds manifest.json)",
)
@er_options
@click.option(
    "--smart-language",
    default=None,
    help="Language code for the labels written to ER (default: the bundle's default)",
)
@click.option(
    "--timezone",
    default=None,
    help="Assert the bundle's timezone (IANA name); a mismatch stops the run",
)
@click.option(
    "--replace-segment-schema",
    is_flag=True,
    help="Overwrite the universal patrol fields instead of merging with the site's",
)
@click.option(
    "--roster-group",
    default=None,
    help=(
        "Subject group to add the ranger subjects to "
        "(default: the patrol configuration's first member group)"
    ),
)
@click.option(
    "--checklist",
    "checklist_path",
    default=None,
    help="Where to write checklist.md (default: next to the bundle directory)",
)
@click.pass_context
def patrol_datamodel_cmd(
    ctx,
    config_file,
    bundle_dir,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_language,
    timezone,
    replace_segment_schema,
    roster_group,
    checklist_path,
):
    """Create or update the ER patrol types, universal patrol fields, choices and
    ranger subjects a SMART conservation area needs, from a smart-able bundle.

    Idempotent: a second run against an unchanged bundle makes no writes.
    Ends with an admin checklist for the steps the API cannot do.
    """
    from pathlib import Path

    bundle_path, er, language, tz = _resolve_bundle_options(
        config_file,
        bundle_dir,
        er_endpoint,
        er_token,
        er_username,
        er_password,
        er_id,
        smart_language,
        timezone,
    )
    try:
        bundle = load_bundle(Path(bundle_path), language=language)
    except BundleError as e:
        raise click.ClickException(str(e)) from None
    _check_bundle_timezone(bundle, tz)
    er_client = _make_er_client(
        endpoint=er.endpoint, token=er.token, username=er.login, password=er.password
    )
    if ctx.obj and ctx.obj.get("dry_run"):
        er_client = DryRunERClient(er_client)
        click.echo("Dry run mode: no writes will be sent to ER.", err=True)
    out = (
        Path(checklist_path)
        if checklist_path
        else Path(bundle_path).resolve().parent / "checklist.md"
    )
    result = run_patrol_datamodel(
        ERPatrolAPI(er_client),
        er_client,
        bundle,
        replace_segment_schema=replace_segment_schema,
        roster_group=roster_group,
        choices_base_url=er.choices_base_url,
        schema_backup_dir=out.parent,
    )
    out.write_text(render_checklist(result, bundle), encoding="utf-8")
    click.echo(format_summary(result))
    if not (ctx.obj and ctx.obj.get("dry_run")):
        record = write_run_record(result, bundle, er.endpoint, out.parent)
        if record:
            click.echo(f"Run record (what changed, for undoing it) written to {record}")
    click.echo(f"Checklist written to {out}")
    for item in result.checklist:
        click.echo(f"  - {item.title}")
    if result.stats.errors:
        ctx.exit(1)


def _event_type_sets(
    args: tuple, prefix: str | None, skip_models: tuple = (), skip_categories: tuple = ()
) -> tuple:
    """--event-type-set values as EventTypeSets: PREFIX is the base data
    model's set, CM_UUID=PREFIX a configurable model's. --skip-category
    values name what a set leaves out: HKEY for the base data model's set,
    CM_UUID=HKEY for a configurable model's."""
    from .event_type_routes import EventTypeSet, norm_model

    if args and prefix:
        raise click.UsageError(
            "--event-type-set and --event-type-prefix cannot be used together: "
            "a set names its own prefix"
        )
    if (skip_models or skip_categories) and not args:
        raise click.UsageError(
            "--skip-model and --skip-category need --event-type-set: they "
            "choose among the sets' history"
        )
    skips: dict = {}
    for arg in skip_categories:
        model, _, hkey = arg.rpartition("=")
        if not hkey:
            raise click.UsageError(
                f"--skip-category {arg!r}: give HKEY or CM_UUID=HKEY"
            )
        skips.setdefault(norm_model(model), set()).add(hkey)
    sets = []
    for arg in args:
        model, eq, set_prefix = arg.rpartition("=")
        if not set_prefix or (eq and not model):
            raise click.UsageError(
                f"--event-type-set {arg!r}: give PREFIX (the base data model) "
                "or CM_UUID=PREFIX (a configurable model)"
            )
        sets.append(
            EventTypeSet(
                model or None,
                set_prefix,
                frozenset(skips.pop(norm_model(model), ())),
            )
        )
    if sum(1 for s in sets if s.model is None) > 1:
        raise click.UsageError(
            "--event-type-set: only one set can be the base data model's "
            "(a PREFIX with no CM_UUID=)"
        )
    if skips:
        raise click.UsageError(
            "--skip-category names a model with no --event-type-set: "
            + ", ".join(sorted(m or "the base data model" for m in skips))
        )
    return tuple(sets)


@main.command("patrol-preflight")
@click.option(
    "--config",
    "config_file",
    type=click.Path(exists=True),
    help="YAML config file (as for patrol-datamodel)",
)
@click.option(
    "--bundle",
    "bundle_dir",
    type=click.Path(file_okay=False),
    help="smart-able migration bundle directory",
)
@er_options
@click.option(
    "--smart-language", default=None, help="Language the import will use for labels"
)
@click.option(
    "--timezone", default=None, help="Assert the bundle's timezone (IANA name)"
)
@click.option(
    "--event-type-prefix",
    default=None,
    help=(
        "Prefix of the data model push to import against "
        "(smart-ca-import, smart-ca-import_<cm uuid>, or the CA uuid)"
    ),
)
@click.option(
    "--event-type-set",
    "event_type_set_args",
    multiple=True,
    metavar="[CM_UUID=]PREFIX",
    help=(
        "A set of event types to route observations across, by its value "
        "prefix: PREFIX for the base data model, CM_UUID=PREFIX for a "
        "configurable model. Repeatable; in place of --event-type-prefix"
    ),
)
@click.option(
    "--skip-model",
    "skip_models",
    multiple=True,
    metavar="CM_UUID",
    help=(
        "With --event-type-set: leave out the observations whose waypoint "
        "names this configurable model. Repeatable"
    ),
)
@click.option(
    "--skip-category",
    "skip_category_args",
    multiple=True,
    metavar="[CM_UUID=]HKEY",
    help=(
        "With --event-type-set: leave out the observations bound for this "
        "category of a set (HKEY: the base data model's). Repeatable"
    ),
)
@click.option(
    "--event-type-version",
    type=click.Choice(["v1", "v2"]),
    default=None,
    help="Event type API version (default: earthranger.event_type_version, v2)",
)
@click.option("--json", "as_json", is_flag=True, help="Print the report as JSON")
@click.pass_context
def patrol_preflight_cmd(
    ctx,
    config_file,
    bundle_dir,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_language,
    timezone,
    event_type_prefix,
    event_type_set_args,
    skip_models,
    skip_category_args,
    event_type_version,
    as_json,
):
    """Read-only check that an ER site is ready for import-patrols.

    Exit status: 0 no blocking findings, 2 blocking findings, 1 error.
    """
    from pathlib import Path

    event_type_sets = _event_type_sets(
        event_type_set_args, event_type_prefix, skip_models, skip_category_args
    )
    bundle_path, er, language, tz = _resolve_bundle_options(
        config_file,
        bundle_dir,
        er_endpoint,
        er_token,
        er_username,
        er_password,
        er_id,
        smart_language,
        timezone,
    )
    try:
        bundle = load_bundle(Path(bundle_path), language=language)
    except BundleError as e:
        raise click.ClickException(str(e)) from None
    er_client = _make_er_client(
        endpoint=er.endpoint, token=er.token, username=er.login, password=er.password
    )
    report = run_preflight(
        ERPatrolAPI(er_client),
        bundle,
        timezone=tz,
        event_type_prefix=event_type_prefix,
        event_type_version=event_type_version or er.event_type_version,
        event_type_sets=event_type_sets,
        skip_models=tuple(skip_models),
    )
    click.echo(render_json(report) if as_json else render_text(report))
    ctx.exit(report.exit_code)


@main.command("import-patrols")
@click.option(
    "--config",
    "config_file",
    type=click.Path(exists=True),
    help="YAML config file (as for patrol-datamodel)",
)
@click.option(
    "--bundle",
    "bundle_dir",
    type=click.Path(file_okay=False),
    help="smart-able migration bundle directory",
)
@er_options
@click.option("--smart-language", default=None, help="Language for labels")
@click.option(
    "--timezone", default=None, help="Assert the bundle's timezone (IANA name)"
)
@click.option(
    "--event-type-prefix",
    default=None,
    help="Prefix of the data model push to import against",
)
@click.option(
    "--event-type-set",
    "event_type_set_args",
    multiple=True,
    metavar="[CM_UUID=]PREFIX",
    help=(
        "A set of event types to route observations across, by its value "
        "prefix: PREFIX for the base data model, CM_UUID=PREFIX for a "
        "configurable model. Repeatable; in place of --event-type-prefix"
    ),
)
@click.option(
    "--skip-model",
    "skip_models",
    multiple=True,
    metavar="CM_UUID",
    help=(
        "With --event-type-set: leave out the observations whose waypoint "
        "names this configurable model. Repeatable"
    ),
)
@click.option(
    "--skip-category",
    "skip_category_args",
    multiple=True,
    metavar="[CM_UUID=]HKEY",
    help=(
        "With --event-type-set: leave out the observations bound for this "
        "category of a set (HKEY: the base data model's). Repeatable"
    ),
)
@click.option("--event-type-version", type=click.Choice(["v1", "v2"]), default=None)
@click.option(
    "--since",
    type=click.DateTime(["%Y-%m-%d"]),
    default=None,
    help="Only patrols starting on or after this date",
)
@click.option(
    "--until",
    type=click.DateTime(["%Y-%m-%d"]),
    default=None,
    help="Only patrols starting on or before this date",
)
@click.option(
    "--patrol",
    "patrol_ids",
    multiple=True,
    help="A SMART patrol id or uuid (repeatable)",
)
@click.option("--limit", type=int, default=None, help="At most N patrols, and at most N independent incidents")
@click.option("--skip-events", is_flag=True, help="Do not import waypoint events, nor independent incidents")
@click.option("--skip-tracks", is_flag=True, help="Do not import track points")
@click.option(
    "--skip-patrols-without-observations",
    is_flag=True,
    help="Do not import the patrols that have no observation",
)
@click.option("--skip-incidents", is_flag=True, help="Do not import independent incidents (waypoints recorded outside any patrol)")
@click.option(
    "--allow-blocking",
    is_flag=True,
    help="Skip patrols with blocking preflight findings instead of stopping",
)
@click.option(
    "--ledger",
    "ledger_path",
    type=click.Path(dir_okay=False),
    default=None,
    help="Import ledger (default: import-ledger.json beside the bundle)",
)
@click.option(
    "--workers",
    type=click.IntRange(1, 32),
    default=1,
    show_default=True,
    help="Import this many patrols at a time (one ER connection each). "
    "Dry runs always use one.",
)
@click.pass_context
def import_patrols_cmd(
    ctx,
    config_file,
    bundle_dir,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_language,
    timezone,
    event_type_prefix,
    event_type_set_args,
    skip_models,
    skip_category_args,
    event_type_version,
    since,
    until,
    patrol_ids,
    limit,
    skip_events,
    skip_tracks,
    skip_patrols_without_observations,
    skip_incidents,
    allow_blocking,
    ledger_path,
    workers,
):
    """Import a bundle's patrols, waypoint events and tracks into EarthRanger.

    Runs the patrol-preflight checks first. Exit status: 0 done, 1 some
    patrols failed, 2 blocking preflight findings.
    """
    from importlib.metadata import version as pkg_version
    from pathlib import Path
    from urllib.parse import urlparse

    from . import patrol_import
    from .import_ledger import ImportLedger
    from .patrol_ids import namespace

    event_type_sets = _event_type_sets(
        event_type_set_args, event_type_prefix, skip_models, skip_category_args
    )
    bundle_path, er, language, tz = _resolve_bundle_options(
        config_file,
        bundle_dir,
        er_endpoint,
        er_token,
        er_username,
        er_password,
        er_id,
        smart_language,
        timezone,
    )
    try:
        bundle = load_bundle(Path(bundle_path), language=language)
    except BundleError as e:
        raise click.ClickException(str(e)) from None
    _check_bundle_timezone(bundle, tz)
    er_client = _make_er_client(
        endpoint=er.endpoint, token=er.token, username=er.login, password=er.password
    )
    dry = bool(ctx.obj and ctx.obj.get("dry_run"))
    if dry:
        er_client = DryRunERClient(er_client)
        click.echo("Dry run mode: no writes will be sent to ER.", err=True)
    if dry and workers > 1:
        click.echo(
            "Dry run: using one worker so the planned writes read in order.", err=True
        )
        workers = 1

    def api_factory():
        return ERPatrolAPI(
            _make_er_client(
                endpoint=er.endpoint,
                token=er.token,
                username=er.login,
                password=er.password,
            )
        )

    ledger = ImportLedger(
        Path(ledger_path)
        if ledger_path
        else Path(bundle_path).resolve().parent / "import-ledger.json",
        f"{urlparse(er.endpoint).netloc}|{bundle.ca_uuid}",
        read_only=dry,
    )
    opts = patrol_import.ImportOptions(
        since=since.date() if since else None,
        until=until.date() if until else None,
        patrols=tuple(patrol_ids),
        limit=limit,
        skip_events=skip_events,
        skip_tracks=skip_tracks,
        skip_incidents=skip_incidents,
        allow_blocking=allow_blocking,
        event_type_prefix=event_type_prefix,
        event_type_sets=event_type_sets,
        skip_models=tuple(skip_models),
        skip_patrols_without_observations=skip_patrols_without_observations,
        event_type_version=event_type_version or er.event_type_version,
        timezone=tz,
        workers=workers,
    )
    extra = {"api_factory": api_factory} if workers > 1 else {}
    result = patrol_import.run_import(
        ERPatrolAPI(er_client),
        bundle,
        endpoint=er.endpoint,
        ledger=ledger,
        opts=opts,
        ns=namespace(er.endpoint, bundle.ca_uuid, er.patrol_namespace),
        importer_version=pkg_version("er-smart-sync"),
        **extra,
    )
    if result.stopped:
        click.echo(render_text(result.report))
        click.echo(
            "Fix the blocking findings, or pass --allow-blocking to skip "
            "the affected patrols."
        )
    else:
        click.echo(patrol_import.format_result(result, bundle))
    ctx.exit(result.exit_code)


# ── copy-event-type subcommand (ER → ER) ────────────────────────


@main.command("copy-event-type")
@click.option(
    "--source-endpoint",
    required=True,
    help="Source EarthRanger site (bare domain, scheme + host, or full API root)",
)
@click.option("--source-token", default="", help="Source ER API token")
@click.option("--source-username", default="", help="Source ER username")
@click.option("--source-password", default="", help="Source ER password")
@click.option(
    "--event-type-value",
    required=True,
    help="`value` of the event type to copy from the source",
)
@click.option(
    "--dest-endpoint",
    required=True,
    help="Destination EarthRanger site (bare domain, scheme + host, or full API root)",
)
@click.option("--dest-token", default="", help="Destination ER API token")
@click.option("--dest-username", default="", help="Destination ER username")
@click.option("--dest-password", default="", help="Destination ER password")
@click.option(
    "--target-event-category",
    required=True,
    help="`value` of the destination event category to attach the copy to "
    "(must already exist on the destination)",
)
@click.option(
    "--version",
    "version",
    type=click.Choice(["v1", "v2"]),
    default="v2",
    help="EarthRanger event-type API version on both sites. Default: v2.",
)
@click.pass_context
def copy_event_type_cmd(
    ctx,
    source_endpoint,
    source_token,
    source_username,
    source_password,
    event_type_value,
    dest_endpoint,
    dest_token,
    dest_username,
    dest_password,
    target_event_category,
    version,
):
    """Copy one event type from a source ER site to a destination ER site.

    For v2 event types, also copies the choice option-sets the schema
    references onto the destination. The target category must already exist
    on the destination. Honors the global --dry-run flag (no writes to the
    destination).
    """
    if not source_token and not (source_username and source_password):
        raise click.UsageError(
            "source auth requires either --source-token or both "
            "--source-username and --source-password."
        )
    if not dest_token and not (dest_username and dest_password):
        raise click.UsageError(
            "dest auth requires either --dest-token or both "
            "--dest-username and --dest-password."
        )

    source_client = _make_er_client(
        endpoint=source_endpoint,
        token=source_token,
        username=source_username,
        password=source_password,
    )
    dest_client = _make_er_client(
        endpoint=dest_endpoint,
        token=dest_token,
        username=dest_username,
        password=dest_password,
    )

    if ctx.obj and ctx.obj.get("dry_run"):
        dest_client = DryRunERClient(dest_client)
        click.echo(
            "Dry run mode: no writes will be sent to the destination ER.",
            err=True,
        )

    try:
        stats = copy_event_type(
            source_client=source_client,
            dest_client=dest_client,
            value=event_type_value,
            target_category=target_event_category,
            version=version,
        )
    except (EventTypeNotFound, TargetCategoryMissing) as e:
        raise click.ClickException(str(e)) from e

    click.echo(f"Event type {event_type_value!r}: {stats.event_type_action}")
    click.echo(f"Choice fields copied: {stats.choice_fields_copied}")
    cs = stats.choices
    click.echo(
        f"Choices: created={cs.created} updated={cs.updated} "
        f"unchanged={cs.unchanged} deactivated={cs.deactivated} "
        f"errored={cs.errored}"
    )
    if cs.errored > 0:
        raise click.ClickException(f"{cs.errored} choice operations failed")


# ── validate-config subcommand ──────────────────────────────────


@main.command("config-template")
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    default=None,
    help="Write the template to this path instead of stdout.",
)
def config_template_cmd(output):
    """Print a commented YAML config template.

    The template lists every key the YAML config file accepts, with comments
    explaining each. Pipe to a file to bootstrap your own config:

        er-smart-sync config-template > sync.yaml
    """
    template = _CONFIG_YAML_TEMPLATE
    if output:
        with open(output, "w") as f:
            f.write(template)
        click.echo(f"Wrote {output}", err=True)
    else:
        click.echo(template, nl=False)


_CONFIG_YAML_TEMPLATE = """\
# er-smart-sync configuration file.
# Pass to any subcommand via `--config sync.yaml`.
# All fields under `smart:` and `earthranger:` map directly to the
# SmartConnectConfig and EarthRangerConfig models in er_smart_sync.config.

smart:
  # SMART Connect server URL, e.g. https://smart.example.org/server
  endpoint: https://smart.example.org/server

  # SMART login credentials. Used for both data-model sync (SMART → ER)
  # and for fetching conservation-area metadata.
  login: smart-user
  password: smart-secret

  # SMART Connect server version. Determines whether events need a
  # smart_observation_uuid patched onto them (versions < 7.5.3 do).
  version: "7.5.7"

  # Language code used when resolving display names in the data model.
  # Must match a language the SMART data model actually carries — SMART
  # resolves every unmatched label to the literal "n/a". Check the
  # <languages> block at the top of the data-model XML.
  use_language_code: en

  # Conservation-area UUIDs to sync. Required for the `datamodel`,
  # `events`, and `patrols` subcommands when not using --from-file.
  ca_uuids:
    - 00000000-0000-0000-0000-000000000000

  # Optional. Per-CA list of configurable models to push as separate ER
  # event categories. Each entry must have `uuid`, `name`, and
  # `use_with_earth_ranger: true`. Only used by the API-based datamodel
  # sync; not needed when loading from --cm-from-file.
  configurable_models_lists: {}
  # configurable_models_lists:
  #   00000000-0000-0000-0000-000000000000:
  #     - uuid: 11111111-1111-1111-1111-111111111111
  #       name: Incidents Configurable Model
  #       use_with_earth_ranger: true

  # Provider key used when forwarding events/patrols to Gundi routing.
  provider_key: smart_connect

earthranger:
  # Opaque integration identifier. Used as the key in the state file so
  # multiple instances can coexist (e.g. one ER per row).
  id: my-er-instance

  # EarthRanger API root, e.g. https://site.pamdas.org/api/v1.0
  # Bare domain, scheme + host, or the full /api/v1.0 service root.
  endpoint: site.pamdas.org

  # EarthRanger authentication. Provide either `token` OR (`login` and
  # `password`). Token is preferred.
  token: ""
  login: ""
  password: ""

  # Optional. OAuth client_id used when authenticating with login/password.
  # Defaults to "das_web_client".
  client_id: das_web_client

  # EarthRanger event-type API version: "v1" or "v2". Default: v2.
  # v2 is the current EarthRanger event-type shape (JSON Schema 2020-12 +
  # UI envelope). v1 is the legacy shape and is still supported for tenants
  # that haven't enabled v2.
  event_type_version: v2

  # How CM variant groups (categories sharing an hkeyPath) map to ER event
  # types. "split" (default) creates one event type per variant. "consolidate"
  # creates a single event type with a discriminator dropdown and per-variant
  # conditional sections. v2 only; ignored for v1 event types.
  cm_variant_mode: split

  # Convert colliding legacy v1 event types in place (ER's
  # POST /api/v2.0/activity/eventtypes/migrate/) before pushing v2.
  # Default: true. v2 only; skipped under --mode create-only. Set false
  # to leave v1 records alone (colliding values are then skipped).
  migrate_legacy_v1: true

  # URL prefix used in v2 event-type schema $refs (e.g.
  # "{choices_base_url}/choices.json?field=<field>"). Default matches ER's
  # standard /api/v2.0/schemas layout.
  choices_base_url: /api/v2.0/schemas
"""


@main.command("validate-config")
@click.option(
    "--config", "config_file", type=click.Path(exists=True), help="YAML config file"
)
@smart_options
@er_options
def validate_config_cmd(
    config_file,
    smart_api,
    smart_username,
    smart_password,
    smart_version,
    smart_language,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
):
    """Check that SMART and EarthRanger credentials work."""
    config = _build_config(
        config_file=config_file,
        smart_api=smart_api,
        smart_username=smart_username,
        smart_password=smart_password,
        smart_version=smart_version,
        smart_language=smart_language,
        er_endpoint=er_endpoint,
        er_token=er_token,
        er_username=er_username,
        er_password=er_password,
        er_id=er_id,
    )

    sync = ERSmartSynchronizer(config=config)

    er_ok = _try_call(
        sync.er_client.get_event_categories,
        label=f"EarthRanger {config.earthranger.endpoint}",
    )

    smart_ok = True
    if config.smart.endpoint:
        # Hitting any cheap SMART endpoint is enough to validate auth.
        smart_ok = _try_call(
            lambda: (
                list(config.smart.ca_uuids)
                and sync.smart_client.get_conservation_area(
                    ca_uuid=config.smart.ca_uuids[0]
                )
                or sync.smart_client.get_conservation_area(ca_uuid="probe")
            ),
            label=f"SMART Connect {config.smart.endpoint}",
            allow_404=True,
        )
    else:
        click.echo("SMART: no endpoint configured, skipping.")

    if not er_ok or not smart_ok:
        raise click.ClickException("One or more credential checks failed")


def _try_call(fn, *, label: str, allow_404: bool = False) -> bool:
    try:
        fn()
        click.echo(f"OK  {label}")
        return True
    except Exception as e:
        msg = str(e)
        if allow_404 and ("404" in msg or "not found" in msg.lower()):
            click.echo(f"OK  {label} (auth accepted)")
            return True
        click.echo(f"FAIL {label}: {e}", err=True)
        return False


# ── list-cas subcommand ─────────────────────────────────────────


@main.command("list-cas")
@click.option(
    "--config", "config_file", type=click.Path(exists=True), help="YAML config file"
)
@smart_options
@er_options
def list_cas_cmd(
    config_file,
    smart_api,
    smart_username,
    smart_password,
    smart_version,
    smart_language,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
):
    """List the conservation areas reachable on the configured SMART endpoint."""
    config = _build_config(
        config_file=config_file,
        smart_api=smart_api,
        smart_username=smart_username,
        smart_password=smart_password,
        smart_version=smart_version,
        smart_language=smart_language,
        er_endpoint=er_endpoint,
        er_token=er_token,
        er_username=er_username,
        er_password=er_password,
        er_id=er_id,
        require_er=False,
    )

    if not config.smart.endpoint:
        raise click.UsageError(
            "list-cas requires a SMART endpoint (--smart-api or via --config)"
        )

    from smartconnect import SmartClient

    client = SmartClient(
        api=config.smart.endpoint,
        username=config.smart.login,
        password=config.smart.password,
        version=config.smart.version,
        use_language_code=config.smart.use_language_code,
    )

    # SMART exposes CAs via SmartClient.get_conservation_areas (plural) on
    # recent versions; fall back to iterating configured ca_uuids otherwise.
    ca_uuids = config.smart.ca_uuids
    if not ca_uuids and hasattr(client, "get_conservation_areas"):
        cas = client.get_conservation_areas()
        rows = [(c.uuid, c.label, _extract_id(c.label)) for c in cas]
    else:
        rows = []
        for uuid in ca_uuids:
            try:
                ca = client.get_conservation_area(ca_uuid=uuid)
                rows.append((uuid, ca.label, _extract_id(ca.label)))
            except Exception as e:
                rows.append((uuid, f"<error: {e}>", ""))

    if not rows:
        click.echo("No conservation areas found.")
        return

    width = max(len(r[1]) for r in rows)
    click.echo(f"{'UUID':<36}  {'Label':<{width}}  Identifier")
    click.echo("-" * (36 + width + 14))
    for uuid, label, ident in rows:
        click.echo(f"{uuid:<36}  {label:<{width}}  {ident}")


def _extract_id(label: str) -> str:
    """Wrapper for the synchronizer's CA-label extractor (avoids circular import)."""
    return ERSmartSynchronizer.get_identifier_from_ca_label(label)


# ── inspect-datamodel subcommand ────────────────────────────────


@main.command("inspect-datamodel")
@click.option(
    "--config", "config_file", type=click.Path(exists=True), help="YAML config file"
)
@smart_options
@er_options
@click.option("--smart-ca-uuid", help="Conservation area UUID to inspect")
@click.option(
    "--from-file",
    "datamodel_file",
    type=click.Path(exists=True),
    help="Load data model from local XML file instead of SMART API",
)
@click.option(
    "--cm-from-file",
    "cm_file",
    type=click.Path(exists=True),
    help="Load configurable model overlay from local XML file (used with --from-file)",
)
@click.option(
    "--cm-uuid",
    "cm_uuid",
    default=None,
    help="CM UUID (with --cm-from-file). Required for multiple CMs on same SMART CA to"
    " avoid value collisions. Defaults to zero UUID.",
)
@click.option(
    "--ca-identifier",
    "ca_identifier",
    default=None,
    callback=_validate_ca_identifier,
    help=(
        "Short code (2-30 chars; letters, digits, hyphens, underscores) used "
        "as the ER event-category identifier when --from-file is used. Ignored "
        "when --smart-ca-uuid is given (identifier extracted from CA label)."
    ),
)
@click.option(
    "--event-type-version",
    type=click.Choice(["v1", "v2"]),
    default=None,
    help="Schema shape (v1 or v2). Overrides --config; defaults to v2.",
)
@click.option(
    "--cm-variant-mode",
    type=click.Choice(["split", "consolidate"]),
    default=None,
    help=(
        "How to map CM variant groups (categories sharing an hkeyPath) to "
        "ER event types: 'split' (one per variant, default) or 'consolidate' "
        "(one event type + variant selector + conditional sections). v2 only."
    ),
)
def inspect_datamodel_cmd(
    config_file,
    smart_api,
    smart_username,
    smart_password,
    smart_version,
    smart_language,
    er_endpoint,
    er_token,
    er_username,
    er_password,
    er_id,
    smart_ca_uuid,
    datamodel_file,
    cm_file,
    cm_uuid,
    ca_identifier,
    event_type_version,
    cm_variant_mode,
):
    """Show EarthRanger event types that would be created/updated.

    Performs zero writes. Output groups event types by category with schema
    fields, types, and enum values.
    """
    config = _build_config(
        config_file=config_file,
        smart_api=smart_api,
        smart_username=smart_username,
        smart_password=smart_password,
        smart_version=smart_version,
        smart_language=smart_language,
        er_endpoint=er_endpoint,
        er_token=er_token,
        er_username=er_username,
        er_password=er_password,
        er_id=er_id,
        smart_ca_uuids=[smart_ca_uuid] if smart_ca_uuid else None,
        require_er=False,
    )

    # CLI flag overrides config; otherwise inherit from config.
    if event_type_version is None:
        event_type_version = config.earthranger.event_type_version

    from smartconnect import ConfigurableDataModel, SmartClient

    if datamodel_file:
        if not ca_identifier:
            raise click.UsageError(
                "--ca-identifier is required when --from-file is used"
            )
        sclient = SmartClient(
            api="https://tempuri.org/",
            username="",
            password="",
            use_language_code=config.smart.use_language_code,
        )
        dm = sclient.load_datamodel(filename=datamodel_file)
    elif smart_ca_uuid:
        if ca_identifier:
            logger.warning(
                "--ca-identifier %r ignored: identifier will be extracted "
                "from the conservation-area label fetched from the SMART API.",
                ca_identifier,
            )
        sclient = SmartClient(
            api=config.smart.endpoint,
            username=config.smart.login,
            password=config.smart.password,
            version=config.smart.version,
            use_language_code=config.smart.use_language_code,
        )
        dm = sclient.get_data_model(ca_uuid=smart_ca_uuid)
        ca = sclient.get_conservation_area(ca_uuid=smart_ca_uuid)
        ca_identifier = ERSmartSynchronizer.get_identifier_from_ca_label(ca.label)
        if not ca_identifier:
            # Match the runtime sync behavior (push_smart_datamodel_to_earthranger
            # raises on the same condition) — fail with the same actionable message
            # rather than silently rendering "CA: " with a blank identifier.
            raise click.ClickException(
                f"Could not extract a CA identifier from SMART label "
                f"{ca.label!r} (ca_uuid={smart_ca_uuid}). The label must "
                f"contain a bracketed short code, e.g. 'Foasf Reserve [FOASF]'. "
                f"Fix the label in SMART Connect, or use --from-file with "
                f"an explicit --ca-identifier."
            )
    else:
        raise click.UsageError("Either --from-file or --smart-ca-uuid is required.")

    if cm_uuid and not cm_file:
        raise click.UsageError("--cm-uuid requires --cm-from-file")

    cm = None
    if cm_file:
        cm = ConfigurableDataModel(
            use_language_code=config.smart.use_language_code,
            cm_uuid=_resolve_cm_uuid(cm_uuid),
        )
        with open(cm_file) as f:
            cm.load(f.read())

    if warning := describe_unresolved_language(
        config.smart.use_language_code, [dm, cm]
    ):
        click.echo(f"WARNING: {warning}", err=True)

    # For file-based runs, use the same synthetic UUID `datamodel --from-file`
    # uses, so inspect-datamodel previews match the actual sync output
    # (event-type value prefixes and Choice.field $ref URLs both depend on it).
    ca_uuid = smart_ca_uuid or _FILE_BASED_CA_UUID

    if event_type_version == "v2":
        from .smart_to_er_v2 import build_event_types_v2

        # CLI flag overrides config; otherwise inherit from config.
        resolved_variant_mode = cm_variant_mode or config.earthranger.cm_variant_mode

        event_types = build_event_types_v2(
            dm=dm.export_as_dict(),
            cm=cm.export_as_dict() if cm else None,
            ca_uuid=ca_uuid,
            ca_identifier=ca_identifier,
            choices_base_url=config.earthranger.choices_base_url,
            cm_variant_mode=resolved_variant_mode,
        )
        _print_event_type_summary_v2(event_types, ca_identifier=ca_identifier)
        choice_sets = build_choice_sets(
            dm=dm.export_as_dict(),
            cm=cm.export_as_dict() if cm else None,
            ca_uuid=ca_uuid,
            cm_variant_mode=resolved_variant_mode,
        )
        _print_choice_set_summary(choice_sets)
    else:
        from .smart_to_er import build_event_types

        event_types = build_event_types(
            dm=dm.export_as_dict(),
            cm=cm.export_as_dict() if cm else None,
            ca_uuid=ca_uuid,
            ca_identifier=ca_identifier,
        )
        _print_event_type_summary(event_types, ca_identifier=ca_identifier)


def _print_event_type_summary(event_types, *, ca_identifier: str) -> None:
    import json as _json

    click.echo(f"CA: {ca_identifier}")
    click.echo(f"Event types: {len(event_types)}")
    active = [et for et in event_types if et.is_active]
    inactive = [et for et in event_types if not et.is_active]
    click.echo(f"  active:   {len(active)}")
    click.echo(f"  inactive: {len(inactive)}")
    click.echo("")

    for et in event_types:
        active_marker = "" if et.is_active else " [inactive]"
        click.echo(f"- {et.value}{active_marker}")
        click.echo(f"    display: {et.display}")
        if not et.event_schema:
            continue
        schema = _json.loads(et.event_schema).get("schema", {})
        properties = schema.get("properties", {})
        if not properties:
            continue
        click.echo("    fields:")
        for key, prop in properties.items():
            type_part = prop.get("type", "?")
            if "format" in prop:
                type_part = f"{type_part}/{prop['format']}"
            enum = prop.get("enum")
            items = prop.get("items", {})
            if not enum and isinstance(items, dict):
                enum = items.get("enum")
            extras = []
            if enum:
                extras.append(f"enum={enum}")
            if prop.get("readOnly"):
                extras.append("readOnly")
            extras_str = f" ({', '.join(extras)})" if extras else ""
            click.echo(f"      {key}: {type_part}{extras_str}")


def _print_event_type_summary_v2(event_types, *, ca_identifier: str) -> None:
    click.echo(f"CA: {ca_identifier}")
    click.echo(f"Event types: {len(event_types)}")
    active = [et for et in event_types if et.is_active]
    inactive = [et for et in event_types if not et.is_active]
    click.echo(f"  active:   {len(active)}")
    click.echo(f"  inactive: {len(inactive)}")
    click.echo("")

    for et in event_types:
        active_marker = "" if et.is_active else " [inactive]"
        click.echo(f"- {et.value}{active_marker}")
        click.echo(f"    display: {et.display}")
        if not et.event_schema:
            continue
        properties = et.event_schema.get("json", {}).get("properties", {})
        ui_fields = et.event_schema.get("ui", {}).get("fields", {})
        if not properties:
            continue
        click.echo("    fields:")
        for key, prop in properties.items():
            type_part = prop.get("type", "?")
            if "format" in prop:
                type_part = f"{type_part}/{prop['format']}"
            ui = ui_fields.get(key, {})
            extras = []
            ui_type = ui.get("type")
            if ui_type:
                input_type = ui.get("inputType")
                extras.append(
                    f"ui={ui_type}/{input_type}" if input_type else f"ui={ui_type}"
                )
            enum = prop.get("enum")
            items = prop.get("items", {})
            if not enum and isinstance(items, dict):
                enum = items.get("enum")
            if enum:
                extras.append(f"enum={enum}")
            if prop.get("deprecated"):
                extras.append("deprecated")
            extras_str = f" ({', '.join(extras)})" if extras else ""
            click.echo(f"      {key}: {type_part}{extras_str}")


def _print_choice_set_summary(choice_sets) -> None:
    if not choice_sets:
        return
    click.echo("")
    click.echo(f"Choice sets: {len(choice_sets)}")
    for cs in choice_sets:
        click.echo(f"- field: {cs.field}")
        click.echo(f"    options ({len(cs.options)}):")
        for opt in cs.options:
            marker = "" if opt.is_active else " [inactive]"
            click.echo(f"      - {opt.value}: {opt.display}{marker}")
