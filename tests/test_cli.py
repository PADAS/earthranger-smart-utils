import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from er_smart_sync.cli import main
from er_smart_sync.defaults import DryRunERClient

FIXTURE = Path(__file__).parent / "fixtures" / "smart_demo_bundle"


def test_cli_help():
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "Synchronize SMART Connect" in result.output


def test_datamodel_help():
    runner = CliRunner()
    result = runner.invoke(main, ["datamodel", "--help"])
    assert result.exit_code == 0
    assert "--from-file" in result.output
    assert "--er-endpoint" in result.output


def test_events_help():
    runner = CliRunner()
    result = runner.invoke(main, ["events", "--help"])
    assert result.exit_code == 0
    assert "--state-file" in result.output


def test_patrols_help():
    runner = CliRunner()
    result = runner.invoke(main, ["patrols", "--help"])
    assert result.exit_code == 0
    assert "--topic" in result.output


def test_datamodel_requires_endpoint_or_config():
    runner = CliRunner()
    result = runner.invoke(main, ["datamodel"])
    assert result.exit_code != 0


def test_events_rejects_endpoint_without_credentials():
    runner = CliRunner()
    result = runner.invoke(
        main, ["events", "--er-endpoint", "https://er.example.com/api/v1.0"]
    )
    assert result.exit_code != 0
    assert "token" in result.output.lower() or "auth" in result.output.lower()


def test_events_accepts_username_password_pair():
    # Should fail later (no SMART endpoint, etc.) but must pass auth validation.
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "events",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-username",
            "alice",
            "--er-password",
            "secret",
        ],
    )
    # Should not fail on auth validation; failure happens later.
    assert "auth" not in (result.output or "").lower() or result.exit_code == 0


# ── --dry-run + new subcommand help ─────────────────────────────


def test_dry_run_flag_in_help():
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])
    assert "--dry-run" in result.output


def test_config_template_outputs_valid_yaml(tmp_path):
    import yaml

    from er_smart_sync.config import SyncConfig

    runner = CliRunner()
    result = runner.invoke(main, ["config-template"])
    assert result.exit_code == 0

    parsed = yaml.safe_load(result.output)
    # The template is a real, parseable config. Fill in the required
    # auth field so SyncConfig instantiation has something concrete.
    parsed["earthranger"]["token"] = "test-token"
    cfg = SyncConfig(**parsed)
    assert cfg.smart.endpoint.startswith("https://")
    assert cfg.earthranger.endpoint.startswith("https://")


def test_config_template_to_file_then_used_by_config_flag(tmp_path):
    # config-template -o sync.yaml; then --config sync.yaml should be
    # accepted by, e.g., the events subcommand (it'll fail later for
    # network reasons but the parse + validation must succeed).
    runner = CliRunner()
    out = tmp_path / "sync.yaml"

    write = runner.invoke(main, ["config-template", "-o", str(out)])
    assert write.exit_code == 0
    assert out.exists()

    # Doctor the on-disk config to have a real token so validation passes.
    text = out.read_text().replace('token: ""', 'token: "abc"')
    out.write_text(text)

    # The events subcommand will fail when it actually tries to reach ER,
    # but it must get past _build_config + _validate_config first.
    result = runner.invoke(main, ["events", "--config", str(out)])
    assert "earthranger.endpoint is required" not in (result.output or "")
    assert "earthranger requires a token" not in (result.output or "")


def test_validate_config_help():
    runner = CliRunner()
    result = runner.invoke(main, ["validate-config", "--help"])
    assert result.exit_code == 0


def test_list_cas_help():
    runner = CliRunner()
    result = runner.invoke(main, ["list-cas", "--help"])
    assert result.exit_code == 0


def test_inspect_datamodel_help():
    runner = CliRunner()
    result = runner.invoke(main, ["inspect-datamodel", "--help"])
    assert result.exit_code == 0
    assert "--from-file" in result.output


def test_datamodel_mode_flag_in_help():
    runner = CliRunner()
    result = runner.invoke(main, ["datamodel", "--help"])
    assert "--mode" in result.output
    assert "create-only" in result.output
    assert "update-only" in result.output


# ── DryRunERClient behavior ─────────────────────────────────────


def test_dry_run_client_passes_through_reads():
    inner = MagicMock()
    inner.get_event_categories.return_value = [{"value": "x"}]
    client = DryRunERClient(inner)
    assert client.get_event_categories() == [{"value": "x"}]


def test_dry_run_client_logs_writes_without_calling_inner():
    inner = MagicMock()
    client = DryRunERClient(inner)
    result = client.post_event_category(data={"value": "x"})
    inner.post_event_category.assert_not_called()
    assert result["dry_run"] is True
    assert client.calls == [("post_event_category", (), {"data": {"value": "x"}})]


def test_dry_run_client_intercepts_patch_and_delete():
    inner = MagicMock()
    client = DryRunERClient(inner)
    client.patch_event_type(event_type={"id": "1"})
    client.delete_event(event_id="x")
    inner.patch_event_type.assert_not_called()
    inner.delete_event.assert_not_called()
    assert [c[0] for c in client.calls] == ["patch_event_type", "delete_event"]


# ── inspect-datamodel against fixture XML ───────────────────────


def test_inspect_datamodel_with_fixture_xml(tmp_path):
    # Build a small SMART data model XML inline. This is the wire format
    # SMART exposes; we use it to test that inspect-datamodel runs end-to-end
    # without touching ER or SMART services.
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<DataModel xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <attributes>
    <attribute key="species" type="LIST" isrequired="false">
      <names language_code="en" value="Species"/>
      <values key="lion" isactive="true">
        <names language_code="en" value="Lion"/>
      </values>
      <values key="tiger" isactive="true">
        <names language_code="en" value="Tiger"/>
      </values>
    </attribute>
    <attribute key="note" type="TEXT" isrequired="false">
      <names language_code="en" value="Note"/>
    </attribute>
  </attributes>
  <categories>
    <category key="incidents" path="incidents" hkeyPath="incidents" isactive="true" ismultiple="false">
      <names language_code="en" value="Incidents"/>
    </category>
    <category key="poaching" path="incidents.poaching" hkeyPath="incidents.poaching" isactive="true" ismultiple="false">
      <names language_code="en" value="Poaching"/>
      <attribute attributekey="species" isactive="true"/>
      <attribute attributekey="note" isactive="true"/>
    </category>
  </categories>
</DataModel>
"""
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(xml)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "TEST",
        ],
    )
    if result.exit_code != 0:
        print(result.output)
        if result.exception:
            raise result.exception
    assert result.exit_code == 0
    assert "Event types" in result.output
    assert "incidents.poaching" in result.output or "poaching" in result.output
    assert "species" in result.output


# ── --dry-run end-to-end via datamodel --from-file ──────────────


def test_datamodel_dry_run_makes_no_writes(tmp_path):
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<DataModel>
  <attributes>
    <attribute key="note" type="TEXT" isrequired="false">
      <names language_code="en" value="Note"/>
    </attribute>
  </attributes>
  <categories>
    <category key="c" path="c" hkeyPath="c" isactive="true" ismultiple="false">
      <names language_code="en" value="C"/>
      <attribute attributekey="note" isactive="true"/>
    </category>
  </categories>
</DataModel>
"""
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(xml)

    # Replace the ERClient that the synchronizer would build with a mock so we
    # can assert no writes hit it. We use a side_effect that fakes a fresh ER.
    mock_inner = MagicMock()
    mock_inner.get_event_categories.return_value = []
    mock_inner.get_event_types.return_value = []

    with patch("er_smart_sync.synchronizer.ERClient", return_value=mock_inner):
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "--dry-run",
                "datamodel",
                "--er-endpoint",
                "https://er.example.com/api/v1.0",
                "--er-token",
                "x",
                "--from-file",
                str(dm_file),
                "--ca-identifier",
                "TEST",
            ],
        )
        if result.exit_code != 0 and result.exception:
            raise result.exception
        assert result.exit_code == 0
        # No write methods called on the inner client.
        mock_inner.post_event_category.assert_not_called()
        mock_inner.post_event_type.assert_not_called()
        mock_inner.patch_event_type.assert_not_called()


def test_cm_from_file_uses_zero_uuid_in_event_type_value(tmp_path):
    # When --cm-from-file is used, we don't have a real configurable-model
    # UUID. The CLI must substitute the all-zero UUID so the resulting
    # event-type `value` is stable and lowercase — not "smart-ca-import_none_..."
    dm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<DataModel>
  <attributes>
    <attribute key="note" type="TEXT" isrequired="false">
      <names language_code="en" value="Note"/>
    </attribute>
  </attributes>
  <categories>
    <category key="c" path="c" hkeyPath="c" isactive="true" ismultiple="false">
      <names language_code="en" value="C"/>
      <attribute attributekey="note" isactive="true"/>
    </category>
  </categories>
</DataModel>
"""
    cm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ConfigurableModel>
  <name language_code="en" value="Test CM"/>
  <nodes>
    <node key="c" categoryKey="c" categoryHkey="c.">
      <name language_code="en" value="C"/>
      <attribute attributeKey="note">
        <option id="IS_VISIBLE" doubleValue="1.0"/>
      </attribute>
    </node>
  </nodes>
  <attributeConfig key="note"/>
</ConfigurableModel>
"""
    dm_file = tmp_path / "dm.xml"
    cm_file = tmp_path / "cm.xml"
    dm_file.write_text(dm_xml)
    cm_file.write_text(cm_xml)

    mock_inner = MagicMock()
    mock_inner.get_event_categories.return_value = []
    mock_inner.get_event_types.return_value = []

    with patch("er_smart_sync.synchronizer.ERClient", return_value=mock_inner):
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "datamodel",
                "--er-endpoint",
                "https://er.example.com/api/v1.0",
                "--er-token",
                "x",
                "--from-file",
                str(dm_file),
                "--cm-from-file",
                str(cm_file),
                "--ca-identifier",
                "TEST",
            ],
        )
        if result.exit_code != 0 and result.exception:
            raise result.exception
        assert result.exit_code == 0

    # Look at what we tried to POST.
    posted_event_types = [
        call.kwargs.get("event_type")
        for call in mock_inner.post_event_type.call_args_list
    ]
    assert posted_event_types, "expected at least one post_event_type call"
    for et in posted_event_types:
        # No "None" / "none" segment.
        assert "_none_" not in et["value"]
        assert "_None_" not in et["value"]
        # Has the zero UUID prefix instead.
        assert "00000000-0000-0000-0000-000000000000" in et["value"]
        # Fully lowercase.
        assert et["value"] == et["value"].lower()


def test_cm_uuid_flag_is_used_in_event_type_value(tmp_path):
    # When a user passes --cm-uuid, that UUID — not the zero placeholder —
    # must appear in the generated event-type values. This is required when
    # the same SMART CA loads multiple configurable models into ER.
    dm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<DataModel>
  <attributes>
    <attribute key="note" type="TEXT" isrequired="false">
      <names language_code="en" value="Note"/>
    </attribute>
  </attributes>
  <categories>
    <category key="c" path="c" hkeyPath="c" isactive="true" ismultiple="false">
      <names language_code="en" value="C"/>
      <attribute attributekey="note" isactive="true"/>
    </category>
  </categories>
</DataModel>
"""
    cm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ConfigurableModel>
  <name language_code="en" value="Test CM"/>
  <nodes>
    <node key="c" categoryKey="c" categoryHkey="c.">
      <name language_code="en" value="C"/>
      <attribute attributeKey="note">
        <option id="IS_VISIBLE" doubleValue="1.0"/>
      </attribute>
    </node>
  </nodes>
  <attributeConfig key="note"/>
</ConfigurableModel>
"""
    dm_file = tmp_path / "dm.xml"
    cm_file = tmp_path / "cm.xml"
    dm_file.write_text(dm_xml)
    cm_file.write_text(cm_xml)

    cm_uuid = "11111111-2222-3333-4444-555555555555"

    mock_inner = MagicMock()
    mock_inner.get_event_categories.return_value = []
    mock_inner.get_event_types.return_value = []

    with patch("er_smart_sync.synchronizer.ERClient", return_value=mock_inner):
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "datamodel",
                "--er-endpoint",
                "https://er.example.com/api/v1.0",
                "--er-token",
                "x",
                "--from-file",
                str(dm_file),
                "--cm-from-file",
                str(cm_file),
                "--cm-uuid",
                cm_uuid,
                "--ca-identifier",
                "TEST",
            ],
        )
        if result.exit_code != 0 and result.exception:
            raise result.exception
        assert result.exit_code == 0

    posted = [
        call.kwargs.get("event_type")
        for call in mock_inner.post_event_type.call_args_list
    ]
    assert posted, "expected at least one post_event_type call"
    for et in posted:
        assert cm_uuid in et["value"]
        # No zero UUID leaks through.
        assert "00000000-0000-0000-0000-000000000000" not in et["value"]


def test_cm_uuid_rejects_invalid_uuid():
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--from-file",
            "/dev/null",
            "--cm-from-file",
            "/dev/null",
            "--cm-uuid",
            "not-a-uuid",
        ],
    )
    assert result.exit_code != 0
    assert "uuid" in result.output.lower()


def test_a_failure_during_the_push_is_not_reported_as_a_usage_error(monkeypatch):
    # pydantic 1.x ValidationError and requests' JSONDecodeError subclass
    # ValueError; only the argument checks become usage errors.
    def broken(*args, **kwargs):
        raise ValueError("ER answered with a non-JSON body")

    monkeypatch.setattr("er_smart_sync.datamodel_push.push_datamodel_files", broken)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--from-file",
            "/dev/null",
            "--ca-identifier",
            "lawin",
        ],
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, ValueError)
    assert "Usage:" not in result.output


def test_include_base_datamodel_pushes_both_dm_and_cm(tmp_path):
    # With --include-base-datamodel, both the base data model and the CM
    # should each be pushed as their own ER event category. That means two
    # post_event_category calls (one for each) and event-type values from both.
    dm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<DataModel>
  <attributes>
    <attribute key="note" type="TEXT" isrequired="false">
      <names language_code="en" value="Note"/>
    </attribute>
  </attributes>
  <categories>
    <category key="c" path="c" hkeyPath="c" isactive="true" ismultiple="false">
      <names language_code="en" value="C"/>
      <attribute attributekey="note" isactive="true"/>
    </category>
  </categories>
</DataModel>
"""
    cm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ConfigurableModel>
  <name language_code="en" value="Test CM"/>
  <nodes>
    <node key="c" categoryKey="c" categoryHkey="c.">
      <name language_code="en" value="C"/>
      <attribute attributeKey="note">
        <option id="IS_VISIBLE" doubleValue="1.0"/>
      </attribute>
    </node>
  </nodes>
  <attributeConfig key="note"/>
</ConfigurableModel>
"""
    dm_file = tmp_path / "dm.xml"
    cm_file = tmp_path / "cm.xml"
    dm_file.write_text(dm_xml)
    cm_file.write_text(cm_xml)

    mock_inner = MagicMock()
    mock_inner.get_event_categories.return_value = []
    mock_inner.get_event_types.return_value = []

    with patch("er_smart_sync.synchronizer.ERClient", return_value=mock_inner):
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "datamodel",
                "--er-endpoint",
                "https://er.example.com/api/v1.0",
                "--er-token",
                "x",
                "--from-file",
                str(dm_file),
                "--cm-from-file",
                str(cm_file),
                "--include-base-datamodel",
                "--ca-identifier",
                "TEST",
            ],
        )
        if result.exit_code != 0 and result.exception:
            raise result.exception
        assert result.exit_code == 0

    # Two distinct event categories created — one for the base DM, one for the CM.
    assert mock_inner.post_event_category.call_count == 2
    posted_categories = [
        call.kwargs.get("data")["value"]
        for call in mock_inner.post_event_category.call_args_list
    ]
    assert len(set(posted_categories)) == 2


def test_include_base_datamodel_requires_cm_from_file():
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--from-file",
            "/dev/null",
            "--include-base-datamodel",
        ],
    )
    assert result.exit_code != 0
    assert "--cm-from-file" in result.output


def test_cm_uuid_requires_cm_from_file():
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--cm-uuid",
            "11111111-2222-3333-4444-555555555555",
        ],
    )
    assert result.exit_code != 0
    assert "--cm-from-file" in result.output


def test_datamodel_event_type_version_v1_flag_overrides_config_default(
    tmp_path, monkeypatch
):
    """--event-type-version v1 should produce a synchronizer with _event_type_version == 'v1'."""
    captured = {}

    def fake_make_sync(config, ctx=None):
        from er_smart_sync.synchronizer import ERSmartSynchronizer

        sync = ERSmartSynchronizer.__new__(ERSmartSynchronizer)
        sync._event_type_version = config.earthranger.event_type_version
        sync.sync_mode = "both"
        sync.datamodel_stats = {
            "categories_created": 0,
            "categories_existing": 0,
            "event_types_created": 0,
            "event_types_updated": 0,
            "event_types_unchanged": 0,
            "event_types_skipped_by_mode": 0,
            "event_types_errored": 0,
        }
        # Stub out the network calls the command would make
        sync.push_smart_ca_datamodel_to_earthranger = lambda **kwargs: None
        sync.synchronize_datamodel = lambda: None
        captured["sync"] = sync
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)

    # Use a dummy XML file (file-based path)
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    # Patch the SmartClient.load_datamodel so we don't actually parse XML
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(),
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--ca-identifier",
            "TEST",
            "--event-type-version",
            "v1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["sync"]._event_type_version == "v1"


def test_datamodel_event_type_version_defaults_to_v2(tmp_path, monkeypatch):
    """No --event-type-version flag → uses config default which is v2."""
    captured = {}

    def fake_make_sync(config, ctx=None):
        from er_smart_sync.synchronizer import ERSmartSynchronizer

        sync = ERSmartSynchronizer.__new__(ERSmartSynchronizer)
        sync._event_type_version = config.earthranger.event_type_version
        sync.sync_mode = "both"
        sync.datamodel_stats = {
            "categories_created": 0,
            "categories_existing": 0,
            "event_types_created": 0,
            "event_types_updated": 0,
            "event_types_unchanged": 0,
            "event_types_skipped_by_mode": 0,
            "event_types_errored": 0,
        }
        sync.push_smart_ca_datamodel_to_earthranger = lambda **kwargs: None
        sync.synchronize_datamodel = lambda: None
        captured["sync"] = sync
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(),
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--ca-identifier",
            "TEST",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["sync"]._event_type_version == "v2"


def test_cm_variant_mode_flag_overrides_config(tmp_path, monkeypatch):
    """--cm-variant-mode consolidate produces synchronizer with matching mode."""
    captured = {}

    def fake_make_sync(config, ctx=None):
        from er_smart_sync.synchronizer import ERSmartSynchronizer

        sync = ERSmartSynchronizer.__new__(ERSmartSynchronizer)
        sync._event_type_version = config.earthranger.event_type_version
        sync._cm_variant_mode = config.earthranger.cm_variant_mode
        sync.sync_mode = "both"
        sync.datamodel_stats = {
            "categories_created": 0,
            "categories_existing": 0,
            "event_types_created": 0,
            "event_types_updated": 0,
            "event_types_unchanged": 0,
            "event_types_skipped_by_mode": 0,
            "event_types_errored": 0,
        }
        sync.push_smart_ca_datamodel_to_earthranger = lambda **kwargs: None
        sync.synchronize_datamodel = lambda: None
        captured["sync"] = sync
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(),
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--ca-identifier",
            "TEST",
            "--cm-variant-mode",
            "consolidate",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["sync"]._cm_variant_mode == "consolidate"


def test_from_file_migrates_legacy_v1_unless_disabled(tmp_path, monkeypatch):
    """--from-file lazily snapshots v1 types so migration runs; flag disables it."""
    from er_smart_sync.synchronizer import ERSmartSynchronizer

    value = "test_cm_a"
    er_client = MagicMock()

    def fake_get_event_types(**kwargs):
        return [{"value": value}] if kwargs.get("version") == "v1" else []

    er_client.get_event_types.side_effect = fake_get_event_types
    er_client._post.return_value = [
        {"event_type": value, "v2_schema": {}, "warnings": [], "errors": []}
    ]

    def fake_make_sync(config, ctx=None):
        sync = ERSmartSynchronizer(
            config=config, er_client=er_client, smart_client=MagicMock()
        )
        sync.skip_choices = True
        et = MagicMock()
        et.value = value
        monkeypatch.setattr(
            "er_smart_sync.synchronizer.build_event_types_v2",
            lambda **kwargs: [et],
        )
        sync.create_or_update_er_event_types = lambda **kwargs: None
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)
    dm = MagicMock()
    dm.export_as_dict.return_value = {"categories": [], "attributes": []}
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: dm,
    )
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")
    args = [
        "datamodel",
        "--from-file",
        str(dm_file),
        "--er-endpoint",
        "https://x/api/v1.0",
        "--er-token",
        "t",
        "--er-id",
        "i",
        "--ca-identifier",
        "TEST",
    ]

    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    er_client._post.assert_called_once()

    er_client._post.reset_mock()
    result = CliRunner().invoke(main, [*args, "--no-migrate-legacy-v1"])
    assert result.exit_code == 0, result.output
    er_client._post.assert_not_called()


def test_inspect_datamodel_v2_prints_field_types(tmp_path, monkeypatch):
    dm_mock = MagicMock()
    dm_mock.export_as_dict.return_value = {
        "categories": [
            {
                "path": "incidents",
                "hkeyPath": "incidents",
                "display": "Incidents",
                "is_multiple": False,
                "is_active": True,
                "attributes": [{"key": "color", "is_active": True}],
            }
        ],
        "attributes": [
            {
                "key": "color",
                "type": "LIST",
                "isrequired": False,
                "display": "Color",
                "options": [
                    {"key": "red", "display": "Red", "isActive": True},
                    {"key": "blue", "display": "Blue", "isActive": True},
                ],
            }
        ],
    }
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: dm_mock,
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "FOASF",
            "--event-type-version",
            "v2",
        ],
    )
    assert result.exit_code == 0, result.output
    # v2 printer should mention CHOICE_LIST or DROPDOWN somewhere
    assert "CHOICE_LIST" in result.output or "DROPDOWN" in result.output
    assert "color" in result.output


def test_datamodel_update_only_skips_creates(tmp_path):
    # With no matching category in ER and --mode update-only, create_or_update
    # should report zero creates and an event_types_skipped_by_mode count of 1.
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<DataModel>
  <attributes>
    <attribute key="note" type="TEXT" isrequired="false">
      <names language_code="en" value="Note"/>
    </attribute>
  </attributes>
  <categories>
    <category key="c" path="c" hkeyPath="c" isactive="true" ismultiple="false">
      <names language_code="en" value="C"/>
      <attribute attributekey="note" isactive="true"/>
    </category>
  </categories>
</DataModel>
"""
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(xml)

    mock_inner = MagicMock()
    mock_inner.get_event_categories.return_value = []
    mock_inner.get_event_types.return_value = []

    with patch("er_smart_sync.synchronizer.ERClient", return_value=mock_inner):
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "datamodel",
                "--er-endpoint",
                "https://er.example.com/api/v1.0",
                "--er-token",
                "x",
                "--from-file",
                str(dm_file),
                "--ca-identifier",
                "TEST",
                "--mode",
                "update-only",
            ],
        )
        if result.exit_code != 0 and result.exception:
            raise result.exception
        assert result.exit_code == 0
        # No category was created.
        mock_inner.post_event_category.assert_not_called()
        # Summary shows the skip (labels render with spaces in stdout).
        assert "event types skipped by mode: 1" in result.output
        assert "categories created: 0" in result.output


def test_config_template_mentions_event_type_version():
    runner = CliRunner()
    result = runner.invoke(main, ["config-template"])
    assert result.exit_code == 0, result.output
    assert "event_type_version" in result.output
    assert "v2" in result.output


def test_choices_subcommand_runs_upsert(tmp_path, monkeypatch):
    """er-smart-sync choices --from-file invokes build_choice_sets + upsert."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    captured = {}

    def fake_build_choice_sets(**kwargs):
        from er_smart_sync.choices import ChoiceOption, ChoiceSet

        captured["build_called"] = True
        return [
            ChoiceSet(
                field="etxxx_color",
                options=(ChoiceOption(value="red", display="Red", is_active=True),),
            )
        ]

    def fake_upsert_choices(*, er_client, choice_sets):
        from er_smart_sync.choices import ChoicesStats

        captured["upsert_called"] = True
        captured["choice_sets"] = choice_sets
        return ChoicesStats(created=1)

    monkeypatch.setattr(
        "er_smart_sync.cli.build_choice_sets",
        fake_build_choice_sets,
    )
    monkeypatch.setattr(
        "er_smart_sync.cli.upsert_choices",
        fake_upsert_choices,
    )
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(export_as_dict=lambda: {"categories": []}),
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "choices",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured.get("build_called") is True
    assert captured.get("upsert_called") is True
    assert "created=1" in result.output or "Created: 1" in result.output


def test_choices_subcommand_exits_nonzero_on_errors(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    monkeypatch.setattr(
        "er_smart_sync.cli.build_choice_sets",
        lambda **kw: [],
    )

    def fake_upsert(**kw):
        from er_smart_sync.choices import ChoicesStats

        return ChoicesStats(errored=1)

    monkeypatch.setattr("er_smart_sync.cli.upsert_choices", fake_upsert)
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(export_as_dict=lambda: {"categories": []}),
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "choices",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
        ],
    )
    assert result.exit_code != 0


def test_choices_subcommand_without_from_file_fails_fast_with_clear_message():
    """choices currently requires --from-file. Without it, the command must
    fail immediately with a message that names the unsupported flags rather
    than letting the user discover the limitation after a long config build."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "choices",
            "--smart-api",
            "https://smart.example.com",
            "--smart-username",
            "u",
            "--smart-password",
            "p",
            "--smart-ca-uuid",
            "some-ca-uuid",
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
        ],
    )
    assert result.exit_code != 0
    # Should mention --from-file and the unsupported API flags explicitly.
    assert "--from-file" in result.output
    assert (
        "API" in result.output
        or "smart-api" in result.output.lower()
        or "ignored" in result.output.lower()
    )


def test_network_timeout_flag_is_configurable(tmp_path, monkeypatch):
    """--network-timeout overrides the process-wide socket timeout default
    (and 0 disables the override entirely so SMART/etc. own timeouts apply)."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    timeouts: list = []

    def fake_set(seconds):
        timeouts.append(seconds)

    monkeypatch.setattr("er_smart_sync.cli._set_network_timeout", fake_set)

    runner = CliRunner()
    # Explicit value passed through.
    result = runner.invoke(main, ["--network-timeout", "45", "config-template"])
    assert result.exit_code == 0, result.output
    assert timeouts[-1] == 45.0

    # 0 disables (the _set_network_timeout body short-circuits, but we
    # at minimum verify the value flows through).
    timeouts.clear()
    result = runner.invoke(main, ["--network-timeout", "0", "config-template"])
    assert result.exit_code == 0, result.output
    assert timeouts[-1] == 0.0


def test_datamodel_skip_choices_flag(tmp_path, monkeypatch):
    """--skip-choices makes the synchronizer skip the choices phase even on v2."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    captured = {}

    def fake_make_sync(config, ctx=None):
        from er_smart_sync.synchronizer import ERSmartSynchronizer

        sync = ERSmartSynchronizer.__new__(ERSmartSynchronizer)
        sync._event_type_version = config.earthranger.event_type_version
        sync.sync_mode = "both"
        sync.skip_choices = False
        sync.datamodel_stats = {
            "categories_created": 0,
            "categories_existing": 0,
            "event_types_created": 0,
            "event_types_updated": 0,
            "event_types_unchanged": 0,
            "event_types_skipped_by_mode": 0,
            "event_types_skipped_by_conflict": 0,
            "event_types_errored": 0,
            "choices_created": 0,
            "choices_updated": 0,
            "choices_unchanged": 0,
            "choices_deactivated": 0,
            "choices_errored": 0,
        }
        sync.push_smart_ca_datamodel_to_earthranger = lambda **kwargs: None
        sync.synchronize_datamodel = lambda: None
        captured["sync"] = sync
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(),
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--ca-identifier",
            "TEST",
            "--event-type-version",
            "v2",
            "--skip-choices",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["sync"].skip_choices is True


def test_datamodel_additive_flag(tmp_path, monkeypatch):
    """--additive reaches the synchronizer on a push from a file."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    captured = {}

    def fake_make_sync(config, ctx=None):
        from er_smart_sync.synchronizer import ERSmartSynchronizer

        sync = ERSmartSynchronizer.__new__(ERSmartSynchronizer)
        sync._event_type_version = config.earthranger.event_type_version
        sync.sync_mode = "both"
        sync.skip_choices = False
        sync.additive = False
        sync.datamodel_stats = {
            "categories_created": 0,
            "categories_existing": 0,
            "event_types_created": 0,
            "event_types_updated": 0,
            "event_types_unchanged": 0,
            "event_types_skipped_by_mode": 0,
            "event_types_skipped_by_conflict": 0,
            "event_types_errored": 0,
            "choices_created": 0,
            "choices_updated": 0,
            "choices_unchanged": 0,
            "choices_deactivated": 0,
            "choices_errored": 0,
        }
        sync.push_smart_ca_datamodel_to_earthranger = lambda **kwargs: None
        sync.synchronize_datamodel = lambda: None
        captured["sync"] = sync
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(),
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--ca-identifier",
            "TEST",
            "--event-type-version",
            "v2",
            "--additive",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["sync"].additive is True


def test_datamodel_additive_is_refused_for_v1_before_any_write(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    made = []
    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", lambda config, ctx=None: made.append(1) or MagicMock())
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")
    result = CliRunner().invoke(
        main,
        ["datamodel", "--from-file", str(dm_file), "--er-endpoint", "https://x/api/v1.0", "--er-token", "t",
         "--er-id", "i", "--ca-identifier", "TEST", "--event-type-version", "v1", "--additive"],
    )
    assert result.exit_code != 0 and "additive needs v2 event types" in result.output


def test_datamodel_additive_needs_a_file():
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    result = CliRunner().invoke(
        main,
        ["datamodel", "--er-endpoint", "https://x/api/v1.0", "--er-token", "t",
         "--smart-api", "https://smart.example/server", "--smart-username", "u",
         "--smart-password", "p", "--additive"],
    )
    assert result.exit_code != 0
    assert "--additive requires --from-file" in result.output


def test_inspect_datamodel_v2_prints_choice_sets(tmp_path, monkeypatch):
    """`inspect-datamodel --event-type-version v2` includes a choices section."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    dm_mock = MagicMock()
    dm_mock.export_as_dict.return_value = {
        "categories": [
            {
                "path": "incidents",
                "hkeyPath": "incidents",
                "display": "Incidents",
                "is_multiple": False,
                "is_active": True,
                "attributes": [{"key": "color", "is_active": True}],
            }
        ],
        "attributes": [
            {
                "key": "color",
                "type": "LIST",
                "isrequired": False,
                "display": "Color",
                "options": [
                    {"key": "red", "display": "Red", "isActive": True},
                    {"key": "blue", "display": "Blue", "isActive": True},
                ],
            }
        ],
    }
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: dm_mock,
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "FOASF",
            "--event-type-version",
            "v2",
        ],
    )
    assert result.exit_code == 0, result.output
    # Output should mention "Choice sets" header and the option keys.
    assert "Choice" in result.output or "choice" in result.output
    assert "red" in result.output
    assert "blue" in result.output


def test_inspect_datamodel_file_based_uses_same_ca_uuid_as_datamodel_push(
    tmp_path, monkeypatch
):
    """Inspect preview's ca_uuid must match what `datamodel --from-file`
    actually POSTs. Otherwise derive_choice_field(...) hashes and the
    resulting $ref URLs would differ between preview and sync — i.e.,
    the preview would lie."""
    from click.testing import CliRunner

    from er_smart_sync.cli import _FILE_BASED_CA_UUID, main

    dm_mock = MagicMock()
    dm_mock.export_as_dict.return_value = {"categories": [], "attributes": []}
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: dm_mock,
    )

    captured: dict = {}

    def fake_build_v2(**kwargs):
        captured["ca_uuid"] = kwargs.get("ca_uuid")
        return []

    monkeypatch.setattr(
        "er_smart_sync.smart_to_er_v2.build_event_types_v2",
        fake_build_v2,
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "FOASF",
            "--event-type-version",
            "v2",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["ca_uuid"] == _FILE_BASED_CA_UUID


def test_inspect_datamodel_api_path_fails_on_unbracketed_label(tmp_path, monkeypatch):
    """API-path inspect should fail with an actionable message when the
    SMART CA label has no bracketed identifier — matches the runtime sync
    behavior in push_smart_datamodel_to_earthranger."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    dm_mock = MagicMock()
    dm_mock.export_as_dict.return_value = {"categories": [], "attributes": []}
    ca_mock = MagicMock()
    ca_mock.label = "Conservation Area Without Brackets"

    monkeypatch.setattr(
        "smartconnect.SmartClient.get_data_model",
        lambda self, ca_uuid: dm_mock,
    )
    monkeypatch.setattr(
        "smartconnect.SmartClient.get_conservation_area",
        lambda self, ca_uuid: ca_mock,
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--smart-api",
            "https://smart.example.com",
            "--smart-username",
            "u",
            "--smart-password",
            "p",
            "--smart-ca-uuid",
            "some-ca-uuid",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
        ],
    )
    assert result.exit_code != 0
    assert "Conservation Area Without Brackets" in result.output
    assert "bracketed" in result.output.lower() or "[" in result.output
    assert "some-ca-uuid" in result.output


def test_inspect_datamodel_v2_passes_config_choices_base_url(tmp_path, monkeypatch):
    """The v2 inspect path must thread choices_base_url from config into
    build_event_types_v2 — otherwise previewed $ref URLs use the hardcoded
    default and don't match what the real sync would emit."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    dm_mock = MagicMock()
    dm_mock.export_as_dict.return_value = {"categories": [], "attributes": []}
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: dm_mock,
    )

    captured: dict = {}

    def fake_build_v2(**kwargs):
        captured["choices_base_url"] = kwargs.get("choices_base_url")
        return []

    monkeypatch.setattr(
        "er_smart_sync.smart_to_er_v2.build_event_types_v2",
        fake_build_v2,
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    config_file = tmp_path / "sync.yaml"
    config_file.write_text(
        "smart:\n"
        "  endpoint: ''\n"
        "  login: ''\n"
        "  password: ''\n"
        "earthranger:\n"
        "  id: i\n"
        "  endpoint: https://er.example.com/api/v1.0\n"
        "  token: t\n"
        "  event_type_version: v2\n"
        "  choices_base_url: /custom/schemas/prefix\n"
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--config",
            str(config_file),
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "FOASF",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["choices_base_url"] == "/custom/schemas/prefix"


def test_inspect_datamodel_respects_config_event_type_version(tmp_path, monkeypatch):
    """When --event-type-version is not passed, fall back to the config value
    instead of hardcoding v2. Otherwise a config that sets event_type_version: v1
    would still get v2 output."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    dm_mock = MagicMock()
    dm_mock.export_as_dict.return_value = {
        "categories": [
            {
                "path": "incidents",
                "hkeyPath": "incidents",
                "display": "Incidents",
                "is_multiple": False,
                "is_active": True,
                "attributes": [{"key": "color", "is_active": True}],
            }
        ],
        "attributes": [
            {
                "key": "color",
                "type": "LIST",
                "isrequired": False,
                "display": "Color",
                "options": [
                    {"key": "red", "display": "Red", "isActive": True},
                ],
            }
        ],
    }
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: dm_mock,
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    # Write a YAML config that pins v1.
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(
        "smart:\n"
        "  endpoint: ''\n"
        "  login: ''\n"
        "  password: ''\n"
        "earthranger:\n"
        "  id: i\n"
        "  endpoint: https://er.example.com/api/v1.0\n"
        "  token: t\n"
        "  event_type_version: v1\n"
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--config",
            str(config_file),
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "FOASF",
            # Note: no --event-type-version; should pick up v1 from config.
        ],
    )
    assert result.exit_code == 0, result.output
    # v1 printer emits inline enums; v2 printer prints "CHOICE_LIST" / "DROPDOWN".
    # Confirm we got v1 output by asserting v2-only markers are absent.
    assert "CHOICE_LIST" not in result.output
    assert "DROPDOWN" not in result.output


def test_config_template_mentions_choices_base_url():
    runner = CliRunner()
    result = runner.invoke(main, ["config-template"])
    assert result.exit_code == 0, result.output
    assert "choices_base_url" in result.output


def test_ca_identifier_validation_accepts_hyphens_and_underscores(
    tmp_path, monkeypatch
):
    """Hyphens and underscores are allowed in ca-identifier."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(export_as_dict=lambda: {"categories": []}),
    )

    def fake_make_sync(config, ctx=None):
        from er_smart_sync.synchronizer import ERSmartSynchronizer

        sync = ERSmartSynchronizer.__new__(ERSmartSynchronizer)
        sync._event_type_version = config.earthranger.event_type_version
        sync.sync_mode = "both"
        sync.skip_choices = False
        sync.datamodel_stats = {
            "categories_created": 0,
            "categories_existing": 0,
            "event_types_created": 0,
            "event_types_updated": 0,
            "event_types_unchanged": 0,
            "event_types_skipped_by_mode": 0,
            "event_types_skipped_by_conflict": 0,
            "event_types_errored": 0,
            "choices_created": 0,
            "choices_updated": 0,
            "choices_unchanged": 0,
            "choices_deactivated": 0,
            "choices_errored": 0,
        }
        sync.push_smart_ca_datamodel_to_earthranger = lambda **kwargs: None
        sync.synchronize_datamodel = lambda: None
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)

    runner = CliRunner()
    for ident in ("smart-import", "smart_import", "FOASF-1", "FOO_BAR_99"):
        result = runner.invoke(
            main,
            [
                "datamodel",
                "--from-file",
                str(dm_file),
                "--er-endpoint",
                "https://x/api/v1.0",
                "--er-token",
                "t",
                "--er-id",
                "i",
                "--ca-identifier",
                ident,
            ],
        )
        assert result.exit_code == 0, (
            f"identifier {ident!r} should be accepted; got: {result.output}"
        )


def test_ca_identifier_validation_rejects_special_chars(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--ca-identifier",
            "has spaces",
        ],
    )
    assert result.exit_code != 0
    assert "2-30" in result.output or "characters" in result.output.lower()


def test_ca_identifier_required_for_file_based_sync(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            # No --ca-identifier
        ],
    )
    assert result.exit_code != 0
    output = result.output.lower()
    assert "ca-identifier" in output or "required" in output


def test_choices_subcommand_accepts_cm_variant_mode(tmp_path, monkeypatch):
    """`choices --cm-variant-mode consolidate` is accepted and passed through
    to build_choice_sets as cm_variant_mode='consolidate'."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    captured = {}

    def fake_build_choice_sets(**kwargs):

        captured["cm_variant_mode"] = kwargs.get("cm_variant_mode")
        return []

    def fake_upsert_choices(*, er_client, choice_sets):
        from er_smart_sync.choices import ChoicesStats

        return ChoicesStats()

    monkeypatch.setattr("er_smart_sync.cli.build_choice_sets", fake_build_choice_sets)
    monkeypatch.setattr("er_smart_sync.cli.upsert_choices", fake_upsert_choices)
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(export_as_dict=lambda: {"categories": []}),
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "choices",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--cm-variant-mode",
            "consolidate",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["cm_variant_mode"] == "consolidate"


def test_choices_subcommand_honors_config_cm_variant_mode_when_flag_omitted(
    tmp_path, monkeypatch
):
    """`choices` should use config.earthranger.cm_variant_mode when the
    --cm-variant-mode flag is not passed. Previously the subcommand
    hardcoded 'split', ignoring the config value."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    captured = {}

    def fake_build_choice_sets(**kwargs):
        captured["cm_variant_mode"] = kwargs.get("cm_variant_mode")
        return []

    def fake_upsert_choices(*, er_client, choice_sets):
        from er_smart_sync.choices import ChoicesStats

        return ChoicesStats()

    monkeypatch.setattr("er_smart_sync.cli.build_choice_sets", fake_build_choice_sets)
    monkeypatch.setattr("er_smart_sync.cli.upsert_choices", fake_upsert_choices)
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: MagicMock(export_as_dict=lambda: {"categories": []}),
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    # Write a config that sets cm_variant_mode to 'consolidate'.
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(
        "smart:\n"
        "  endpoint: ''\n"
        "  login: ''\n"
        "  password: ''\n"
        "earthranger:\n"
        "  id: i\n"
        "  endpoint: https://er.example.com/api/v1.0\n"
        "  token: t\n"
        "  cm_variant_mode: consolidate\n"
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "choices",
            "--config",
            str(config_file),
            "--from-file",
            str(dm_file),
        ],
    )
    assert result.exit_code == 0, result.output
    # Without the flag, the config value 'consolidate' must be forwarded.
    assert captured["cm_variant_mode"] == "consolidate"


def test_inspect_datamodel_accepts_cm_variant_mode(tmp_path, monkeypatch):
    """`inspect-datamodel --cm-variant-mode consolidate` is accepted and passed
    through to both build_event_types_v2 and build_choice_sets."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    captured = {}

    def fake_build_v2(**kwargs):
        captured["v2_variant_mode"] = kwargs.get("cm_variant_mode")
        return []

    def fake_build_choice_sets(**kwargs):
        captured["cs_variant_mode"] = kwargs.get("cm_variant_mode")
        return []

    dm_mock = MagicMock()
    dm_mock.export_as_dict.return_value = {"categories": [], "attributes": []}
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel",
        lambda self, filename: dm_mock,
    )
    monkeypatch.setattr(
        "er_smart_sync.cli.build_choice_sets",
        fake_build_choice_sets,
    )
    # Patch cli module's lazy import scope for smart_to_er_v2
    monkeypatch.setattr(
        "er_smart_sync.smart_to_er_v2.build_event_types_v2",
        fake_build_v2,
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "TEST",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "x",
            "--event-type-version",
            "v2",
            "--cm-variant-mode",
            "consolidate",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured.get("v2_variant_mode") == "consolidate"
    assert captured.get("cs_variant_mode") == "consolidate"


def test_config_template_mentions_cm_variant_mode():
    """The config-template output must include cm_variant_mode so users know
    the field exists and what the default is."""
    from click.testing import CliRunner

    from er_smart_sync.cli import main

    runner = CliRunner()
    result = runner.invoke(main, ["config-template"])
    assert result.exit_code == 0, result.output
    assert "cm_variant_mode" in result.output
    assert "split" in result.output


def test_copy_event_type_cmd_invokes_copy(monkeypatch):
    from click.testing import CliRunner

    from er_smart_sync import cli as cli_module
    from er_smart_sync.choices import ChoicesStats
    from er_smart_sync.er_to_er import CopyEventTypeStats

    captured = {}

    def fake_copy(**kwargs):
        captured.update(kwargs)
        return CopyEventTypeStats(
            event_type_action="created",
            choice_fields_copied=1,
            choices=ChoicesStats(created=3),
        )

    # ERClient is constructed inside the command; stub it so no network call.
    monkeypatch.setattr(cli_module, "_make_er_client", lambda **kw: MagicMock())
    monkeypatch.setattr(cli_module, "copy_event_type", fake_copy)

    runner = CliRunner()
    result = runner.invoke(
        cli_module.main,
        [
            "copy-event-type",
            "--source-endpoint",
            "https://src/api/v1.0",
            "--source-token",
            "srctok",
            "--event-type-value",
            "ca_lion",
            "--dest-endpoint",
            "https://dst/api/v1.0",
            "--dest-token",
            "dsttok",
            "--target-event-category",
            "target_cat",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["value"] == "ca_lion"
    assert captured["target_category"] == "target_cat"
    assert captured["version"] == "v2"
    assert "created" in result.output
    assert "created=3" in result.output


def test_copy_event_type_cmd_requires_auth():
    from click.testing import CliRunner

    from er_smart_sync import cli as cli_module

    runner = CliRunner()
    result = runner.invoke(
        cli_module.main,
        [
            "copy-event-type",
            "--source-endpoint",
            "https://src/api/v1.0",
            "--event-type-value",
            "ca_lion",
            "--dest-endpoint",
            "https://dst/api/v1.0",
            "--dest-token",
            "dsttok",
            "--target-event-category",
            "target_cat",
        ],
    )
    assert result.exit_code != 0
    assert "source" in result.output.lower()


# ── use_language_code plumbing (GH #13) ────────────────────────


def _spanish_only_dm_xml() -> str:
    """A data model whose display names exist only in Spanish."""
    return """<?xml version="1.0" encoding="UTF-8"?>
<DataModel>
  <languages>
    <languages code="es"/>
  </languages>
  <attributes>
    <attribute key="condicion" isrequired="false" type="LIST">
      <names language_code="es" value="CONDICION"/>
      <values key="bueno" isactive="true">
        <names language_code="es" value="BUENO"/>
      </values>
    </attribute>
  </attributes>
  <categories>
    <category key="caminos" ismultiple="false" isactive="true">
      <names language_code="es" value="CAMINOS"/>
      <attributes attributekey="condicion" isactive="true"/>
    </category>
  </categories>
</DataModel>
"""


def _spanish_only_cm_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<ConfigurableModel>
  <languages>
    <language code="es" is_default="true"/>
  </languages>
  <name language_code="es" value="Modelo Configurable"/>
  <nodes>
    <node id="1111">
      <name language_code="es" value="CORREDORES"/>
      <node categoryKey="caminos" categoryHkey="caminos." id="2222">
        <name language_code="es" value="CAMINOS"/>
        <attribute attributeKey="condicion" id="3333" type="LIST" required="false">
          <name language_code="es" value="CONDICION"/>
          <option id="IS_VISIBLE" doubleValue="1.0"/>
        </attribute>
      </node>
    </node>
  </nodes>
</ConfigurableModel>
"""


def _language_config_yaml(language_code: str) -> str:
    return (
        "smart:\n"
        "  endpoint: ''\n"
        "  login: ''\n"
        "  password: ''\n"
        f"  use_language_code: {language_code}\n"
        "earthranger:\n"
        "  id: i\n"
        "  endpoint: https://er.example.com/api/v1.0\n"
        "  token: t\n"
        "  event_type_version: v2\n"
    )


def test_inspect_datamodel_uses_config_language_code(tmp_path):
    """GH #13: `use_language_code` from the YAML config must reach the SMART
    XML parsers. Previously the file-based paths passed the --smart-language
    flag's "en" default instead, so a Spanish-only data model silently
    resolved every label to "n/a"."""
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    cm_file = tmp_path / "cm.xml"
    cm_file.write_text(_spanish_only_cm_xml())
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(_language_config_yaml("es"))

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--config",
            str(config_file),
            "--from-file",
            str(dm_file),
            "--cm-from-file",
            str(cm_file),
            "--ca-identifier",
            "cusuco",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "CAMINOS" in result.output
    assert "n/a" not in result.output


def test_smart_language_flag_overrides_config_language_code(tmp_path, monkeypatch):
    """An explicit --smart-language must still win over the config file."""
    captured: dict = {}

    def fake_load_datamodel(self, filename):
        captured["dm_language"] = self.use_language_code
        dm = MagicMock()
        dm.export_as_dict.return_value = {"categories": [], "attributes": []}
        return dm

    monkeypatch.setattr("smartconnect.SmartClient.load_datamodel", fake_load_datamodel)

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(_language_config_yaml("es"))

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--config",
            str(config_file),
            "--smart-language",
            "fr",
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "cusuco",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["dm_language"] == "fr"


def test_choices_subcommand_uses_config_language_code(tmp_path, monkeypatch):
    """The `choices` subcommand parses XML too, so it needs the same fix —
    otherwise ER Choice display values are all written as "n/a"."""
    captured: dict = {}

    def fake_upsert(*, er_client, choice_sets):
        from er_smart_sync.choices import ChoicesStats

        captured["displays"] = [
            option.display for cs in choice_sets for option in cs.options
        ]
        return ChoicesStats()

    monkeypatch.setattr("er_smart_sync.cli.upsert_choices", fake_upsert)
    monkeypatch.setattr(
        "er_smart_sync.cli._make_synchronizer", lambda config, ctx=None: MagicMock()
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(_language_config_yaml("es"))

    runner = CliRunner()
    result = runner.invoke(
        main,
        ["choices", "--config", str(config_file), "--from-file", str(dm_file)],
    )
    assert result.exit_code == 0, result.output
    assert captured["displays"] == ["BUENO"]


def test_datamodel_from_file_uses_config_language_code(tmp_path, monkeypatch):
    """End-to-end for the reported command shape: `datamodel --config ...
    --from-file ... --cm-from-file ...` must push Spanish labels, not "n/a"."""
    pushed: dict = {}

    class FakeSync:
        sync_mode = "both"
        skip_choices = False
        datamodel_stats: dict = {}

        def push_smart_ca_datamodel_to_earthranger(
            self, *, dm, smart_ca_uuid, ca_identifier, cm
        ):
            pushed["dm"] = dm.export_as_dict()
            pushed["cm"] = cm.export_as_dict() if cm else None

    monkeypatch.setattr(
        "er_smart_sync.cli._make_synchronizer", lambda config, ctx=None: FakeSync()
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    cm_file = tmp_path / "cm.xml"
    cm_file.write_text(_spanish_only_cm_xml())
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(_language_config_yaml("es"))

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--config",
            str(config_file),
            "--from-file",
            str(dm_file),
            "--cm-from-file",
            str(cm_file),
            "--ca-identifier",
            "cusuco",
        ],
    )
    assert result.exit_code == 0, result.output
    assert [c["display"] for c in pushed["dm"]["categories"]] == ["CAMINOS"]
    assert [c["display"] for c in pushed["cm"]["categories"]] == ["CAMINOS"]


def test_unresolved_language_warns_instead_of_silently_writing_na(
    tmp_path, monkeypatch
):
    """GH #13 follow-on: when the requested language matches nothing, every
    label becomes the literal "n/a". That must be reported loudly rather than
    pushed to ER as if it were real data."""
    monkeypatch.setattr(
        "er_smart_sync.cli._make_synchronizer", lambda config, ctx=None: MagicMock()
    )

    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(_language_config_yaml("en"))

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--config",
            str(config_file),
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "cusuco",
        ],
    )
    assert result.exit_code == 0, result.output
    combined = result.output
    assert "en" in combined
    assert "language" in combined.lower()
    assert "es" in combined


# ── --smart-version override semantics ─────────────────────────


def _version_config_yaml(version: str) -> str:
    return (
        "smart:\n"
        "  endpoint: https://smart.example.org/server\n"
        "  login: u\n"
        "  password: p\n"
        f'  version: "{version}"\n'
        "earthranger:\n"
        "  id: i\n"
        "  endpoint: https://er.example.com/api/v1.0\n"
        "  token: t\n"
    )


def _capture_smart_client_kwargs(monkeypatch, captured):
    """Stand in for smartconnect.SmartClient and record its constructor kwargs."""
    import smartconnect

    class FakeSmartClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def get_conservation_areas(self):
            return []

    monkeypatch.setattr(smartconnect, "SmartClient", FakeSmartClient)


def test_smart_version_flag_overrides_config(tmp_path, monkeypatch):
    """--smart-version must win over the config file. SMART versions below
    7.5.3 need smart_observation_uuid patched onto events, so silently
    dropping the flag changes sync behavior, not just a label."""
    captured: dict = {}
    _capture_smart_client_kwargs(monkeypatch, captured)

    config_file = tmp_path / "sync.yaml"
    config_file.write_text(_version_config_yaml("7.0"))

    runner = CliRunner()
    result = runner.invoke(
        main,
        ["list-cas", "--config", str(config_file), "--smart-version", "7.5.7"],
    )
    assert result.exit_code == 0, result.output
    assert captured["version"] == "7.5.7"


def test_config_smart_version_used_when_flag_omitted(tmp_path, monkeypatch):
    """Without the flag, the config's version stands — it must not be
    clobbered by the flag's default."""
    captured: dict = {}
    _capture_smart_client_kwargs(monkeypatch, captured)

    config_file = tmp_path / "sync.yaml"
    config_file.write_text(_version_config_yaml("7.5.7"))

    runner = CliRunner()
    result = runner.invoke(main, ["list-cas", "--config", str(config_file)])
    assert result.exit_code == 0, result.output
    assert captured["version"] == "7.5.7"


def test_smart_version_defaults_without_config_file(monkeypatch):
    """With no --config and no --smart-version, fall back to the documented
    "7.0" default rather than passing None through to SmartClient."""
    captured: dict = {}
    _capture_smart_client_kwargs(monkeypatch, captured)

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "list-cas",
            "--smart-api",
            "https://smart.example.org/server",
            "--er-endpoint",
            "https://er.example.com/api/v1.0",
            "--er-token",
            "t",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["version"] == "7.0"


def test_datamodel_help_lists_no_migrate_legacy_v1():
    runner = CliRunner()
    result = runner.invoke(main, ["datamodel", "--help"])
    assert result.exit_code == 0
    assert "--no-migrate-legacy-v1" in result.output


def test_no_migrate_legacy_v1_flag_disables_config(tmp_path, monkeypatch):
    captured = {}

    def fake_make_sync(config, ctx=None):
        from er_smart_sync.synchronizer import ERSmartSynchronizer

        sync = ERSmartSynchronizer.__new__(ERSmartSynchronizer)
        sync.datamodel_stats = {}
        sync.push_smart_ca_datamodel_to_earthranger = lambda **kwargs: None
        sync.synchronize_datamodel = lambda: None
        captured["config"] = config
        return sync

    monkeypatch.setattr("er_smart_sync.cli._make_synchronizer", fake_make_sync)
    monkeypatch.setattr(
        "smartconnect.SmartClient.load_datamodel", lambda self, filename: MagicMock()
    )
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text("<datamodel/>")

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "datamodel",
            "--from-file",
            str(dm_file),
            "--er-endpoint",
            "https://x/api/v1.0",
            "--er-token",
            "t",
            "--er-id",
            "i",
            "--ca-identifier",
            "TEST",
            "--no-migrate-legacy-v1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["config"].earthranger.migrate_legacy_v1 is False


def test_config_template_lists_migrate_legacy_v1():
    from click.testing import CliRunner

    result = CliRunner().invoke(main, ["config-template"])
    assert result.exit_code == 0
    assert "migrate_legacy_v1: true" in result.output


# ── patrol-datamodel ─────────────────────────────────────────────


def _pd_fixture():
    from pathlib import Path

    return Path(__file__).parent / "fixtures" / "smart_demo_bundle"


def _pd_result(**kw):
    from er_smart_sync.patrol_datamodel import (
        ChecklistItem,
        PatrolDatamodelResult,
        PatrolDatamodelStats,
    )

    stats = PatrolDatamodelStats(**kw)
    item = ChecklistItem("team", "Create the patrol team Alpha", ["do it"])
    return PatrolDatamodelResult(stats=stats, checklist=[item], subject_ids={})


def _pd_args(tmp_path, *extra):
    return [
        "patrol-datamodel",
        "--bundle",
        str(_pd_fixture()),
        "--er-endpoint",
        "x.pamdas.org",
        "--er-token",
        "t",
        "--checklist",
        str(tmp_path / "checklist.md"),
        *extra,
    ]


def test_patrol_datamodel_help():
    result = CliRunner().invoke(main, ["patrol-datamodel", "--help"])
    assert (
        result.exit_code == 0
        and "--bundle" in result.output
        and "--roster-group" in result.output
    )


def test_patrol_datamodel_runs_and_writes_checklist(tmp_path):
    with (
        patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
        patch(
            "er_smart_sync.cli.run_patrol_datamodel",
            return_value=_pd_result(types_created=2),
        ) as run,
    ):
        result = CliRunner().invoke(
            main, _pd_args(tmp_path, "--roster-group", "Rangers")
        )
    assert result.exit_code == 0, result.output
    assert (
        "patrol types: 2 created" in result.output
        and "checklist items: 1" in result.output
    )
    text = (tmp_path / "checklist.md").read_text()
    assert text.startswith("# Admin checklist for Example Conservation Area")
    assert run.call_args.kwargs["roster_group"] == "Rangers"
    assert run.call_args.kwargs["schema_backup_dir"] == tmp_path  # beside the checklist
    assert (
        "inferred" in result.output
    )  # the demo bundle's zone was inferred and no --timezone given


def test_patrol_datamodel_dry_run_wraps_client(tmp_path):
    with (
        patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
        patch(
            "er_smart_sync.cli.run_patrol_datamodel", return_value=_pd_result()
        ) as run,
    ):
        result = CliRunner().invoke(main, ["--dry-run", *_pd_args(tmp_path)])
    assert result.exit_code == 0, result.output
    assert type(run.call_args.args[1]).__name__ == "DryRunERClient"
    assert "Dry run mode" in result.output


def test_patrol_datamodel_timezone_assertion(tmp_path):
    with patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()):
        result = CliRunner().invoke(
            main, _pd_args(tmp_path, "--timezone", "Europe/Paris")
        )
    assert result.exit_code == 1
    assert "Europe/Paris" in result.output and "Africa/Libreville" in result.output
    assert "SMART_ABLE_TIMEZONE=Europe/Paris" in result.output


def test_patrol_datamodel_bad_language_and_bundle(tmp_path):
    with patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()):
        r1 = CliRunner().invoke(main, _pd_args(tmp_path, "--smart-language", "xx"))
        r2 = CliRunner().invoke(
            main,
            [
                "patrol-datamodel",
                "--bundle",
                str(tmp_path),
                "--er-endpoint",
                "x.pamdas.org",
                "--er-token",
                "t",
            ],
        )
    assert r1.exit_code == 1 and "xx" in r1.output and "en" in r1.output
    assert r2.exit_code == 1 and "manifest.json" in r2.output


def test_patrol_datamodel_step_errors_exit_1(tmp_path):
    with (
        patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
        patch(
            "er_smart_sync.cli.run_patrol_datamodel",
            return_value=_pd_result(errors=["segment schema: forbidden"]),
        ),
    ):
        result = CliRunner().invoke(main, _pd_args(tmp_path))
    assert result.exit_code == 1 and "segment schema: forbidden" in result.output


def test_bundle_options_merge_each_flag_into_the_config(tmp_path):
    from er_smart_sync.cli import _resolve_bundle_options

    cfg = tmp_path / "sync.yaml"
    cfg.write_text(
        "earthranger:\n"
        "  id: site\n"
        "  endpoint: https://a.pamdas.org/api/v1.0\n"
        "  token: from-config\n"
        "  choices_base_url: /custom\n"
        "bundle:\n"
        "  path: /b\n"
    )

    def er(**flags):
        args = dict(
            er_endpoint=None,
            er_token=None,
            er_username=None,
            er_password=None,
            er_id="cli",
        )
        args.update(flags)
        return _resolve_bundle_options(
            str(cfg),
            None,
            args["er_endpoint"],
            args["er_token"],
            args["er_username"],
            args["er_password"],
            args["er_id"],
            None,
            None,
        )[1]

    token_only = er(er_token="from-flag")
    assert (token_only.token, token_only.endpoint) == (
        "from-flag",
        "https://a.pamdas.org/api/v1.0",
    )
    endpoint_only = er(er_endpoint="b.pamdas.org")
    assert endpoint_only.endpoint == "https://b.pamdas.org/api/v1.0"
    assert (endpoint_only.token, endpoint_only.choices_base_url, endpoint_only.id) == (
        "from-config",
        "/custom",
        "site",
    )
    assert er(er_id="other").id == "other"


def test_patrol_datamodel_writes_a_run_record_only_for_real_runs(tmp_path):
    import json

    changes = [{"kind": "patrol_type", "action": "created", "value": "patrol_foot"}]
    for dry in (True, False):
        with (
            patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
            patch(
                "er_smart_sync.cli.run_patrol_datamodel",
                return_value=_pd_result(changes=list(changes)),
            ),
        ):
            args = (["--dry-run"] if dry else []) + _pd_args(tmp_path)
            result = CliRunner().invoke(main, args)
        assert result.exit_code == 0, result.output
        records = list(tmp_path.glob("patrol-datamodel-run-*.json"))
        assert len(records) == (0 if dry else 1)
    assert json.loads(records[0].read_text())["changes"] == changes
    assert "Run record" in result.output


def test_datamodel_bundle_sets_observed_categories(tmp_path, monkeypatch):
    sync = MagicMock()
    sync.datamodel_stats = {}
    monkeypatch.setattr(
        "er_smart_sync.cli._make_synchronizer", lambda config, ctx=None: sync
    )
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    bundle = Path(__file__).parent / "fixtures" / "smart_demo_bundle"
    args = ["datamodel", "--from-file", str(dm_file), "--ca-identifier", "demo"]
    args += ["--er-endpoint", "er.test", "--er-token", "t"]
    result = CliRunner().invoke(main, args + ["--bundle", str(bundle)])
    assert result.exit_code == 0, result.output
    assert "animals.sign." in sync.observed_categories
    result = CliRunner().invoke(
        main, args + ["--bundle", str(bundle), "--event-type-version", "v1"]
    )
    assert result.exit_code == 2 and "v2" in result.output


def test_patrol_preflight_exit_codes_and_json(tmp_path):
    from er_smart_sync.preflight import BLOCKING, Finding, PreflightReport

    def report(findings):
        return PreflightReport(
            findings=findings,
            context={
                "conservation_area": {"id": "SMART", "name": "Demo"},
                "patrols": 5,
            },
        )

    args = [
        "patrol-preflight",
        "--bundle",
        str(_pd_fixture()),
        "--er-endpoint",
        "x.pamdas.org",
        "--er-token",
        "t",
    ]
    with (
        patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
        patch("er_smart_sync.cli.run_preflight", return_value=report([])) as run,
    ):
        ok = CliRunner().invoke(main, args + ["--event-type-prefix", "smart-ca-import"])
    assert ok.exit_code == 0, ok.output
    assert "All clear" in ok.output
    assert run.call_args.kwargs["event_type_prefix"] == "smart-ca-import"
    blocked = report(
        [Finding("teams", BLOCKING, "m", "f", count=1, affected_patrols=["p"])]
    )
    with (
        patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
        patch("er_smart_sync.cli.run_preflight", return_value=blocked),
    ):
        r = CliRunner().invoke(main, args + ["--json"])
    assert r.exit_code == 2 and json.loads(r.output)["blocking"][0]["code"] == "teams"


def test_patrol_preflight_bad_bundle(tmp_path):
    with patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()):
        r = CliRunner().invoke(
            main,
            [
                "patrol-preflight",
                "--bundle",
                str(tmp_path),
                "--er-endpoint",
                "x",
                "--er-token",
                "t",
            ],
        )
    assert r.exit_code == 1 and "manifest.json" in r.output


def test_import_patrols_wires_options_and_exit_code(tmp_path, monkeypatch):
    seen = {}

    def fake_run(api, bundle, *, endpoint, ledger, opts, ns, importer_version):
        from er_smart_sync.patrol_import import ImportResult

        seen.update(opts=opts, ledger=ledger, endpoint=endpoint)
        r = ImportResult()
        r.failed["x"] = "boom"
        return r

    monkeypatch.setattr("er_smart_sync.patrol_import.run_import", fake_run)
    monkeypatch.setattr("er_smart_sync.cli._make_er_client", lambda **k: MagicMock())
    bundle = Path(__file__).parent / "fixtures" / "smart_demo_bundle"
    result = CliRunner().invoke(
        main,
        [
            "import-patrols",
            "--bundle",
            str(bundle),
            "--er-endpoint",
            "er.test",
            "--er-token",
            "t",
            "--since",
            "2012-01-01",
            "--patrol",
            "SMART_000001",
            "--skip-tracks",
            "--limit",
            "3",
            "--ledger",
            str(tmp_path / "l.json"),
        ],
    )
    assert result.exit_code == 1, result.output
    o = seen["opts"]
    assert o.since.isoformat() == "2012-01-01" and o.patrols == ("SMART_000001",)
    assert o.skip_tracks and o.limit == 3 and not seen["ledger"].read_only
    assert "FAILED" in result.output


def test_import_patrols_workers_flag_and_dry_run_guard(tmp_path, monkeypatch):
    from er_smart_sync import cli, patrol_import

    seen = {}

    def fake_run_import(api, bundle, **kw):
        seen["workers"] = kw["opts"].workers
        seen["factory"] = kw.get("api_factory")
        return patrol_import.ImportResult()

    monkeypatch.setattr(patrol_import, "run_import", fake_run_import)
    monkeypatch.setattr(cli, "_make_er_client", lambda **k: MagicMock())
    monkeypatch.setattr(cli, "_check_bundle_timezone", lambda b, tz: None)
    args = [
        "import-patrols",
        "--bundle",
        str(FIXTURE),
        "--er-endpoint",
        "site.pamdas.org",
        "--er-token",
        "t",
        "--timezone",
        "Africa/Libreville",
        "--ledger",
        str(tmp_path / "l.json"),
    ]
    res = CliRunner().invoke(main, args + ["--workers", "4"])
    assert res.exit_code == 0, res.output
    assert seen["workers"] == 4 and callable(seen["factory"])
    res = CliRunner().invoke(main, ["--dry-run"] + args + ["--workers", "4"])
    assert res.exit_code == 0, res.output
    assert seen["workers"] == 1 and "one worker" in res.output


@pytest.fixture
def stalled_server():
    """A server that accepts connections and never answers."""
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    held = []

    def accept():
        try:
            while True:
                held.append(srv.accept())
        except OSError:  # closed at teardown
            pass

    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}"
    for conn, _ in held:
        conn.close()
    srv.close()


@pytest.fixture
def restore_transport(monkeypatch):
    import socket

    import requests

    # restored at teardown: the setter changes process-wide state
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter, "send", requests.adapters.HTTPAdapter.send
    )
    old = socket.getdefaulttimeout()
    yield
    socket.setdefaulttimeout(old)


# erclient posts JSON on a session and files with requests.post. requests sends
# a missing timeout as an explicit unlimited one, which overrides the socket
# default, so the setter must bound requests itself.
@pytest.mark.parametrize("how", ["session", "module"])
def test_network_timeout_bounds_a_stalled_response(
    stalled_server, restore_transport, how
):
    import time

    import requests

    from er_smart_sync.cli import _set_network_timeout

    _set_network_timeout(0.5)
    post = requests.Session().post if how == "session" else requests.post
    t0 = time.monotonic()
    with pytest.raises(requests.exceptions.Timeout):
        post(stalled_server + "/api/v1.0/activity/events", data="[]")
    assert time.monotonic() - t0 < 5


def test_network_timeout_keeps_a_callers_own_timeout(monkeypatch, restore_transport):
    import requests

    from er_smart_sync.cli import _set_network_timeout

    seen = []
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda self, request, **kw: seen.append(kw.get("timeout")),
    )
    _set_network_timeout(30)
    adapter = requests.adapters.HTTPAdapter()
    adapter.send(None, timeout=None)
    adapter.send(None, timeout=7)
    adapter.send(None)
    _set_network_timeout(30)  # a second call replaces the wrapper, never stacks one
    adapter.send(None, timeout=None)
    _set_network_timeout(None)  # disabled: requests is left as it is
    assert seen == [30, 7, 30, 30]


# ── read-only commands that never reach EarthRanger (GH #55) ────


def test_inspect_datamodel_from_file_needs_no_earthranger_settings(tmp_path):
    """GH #55: a file-based inspect reads one XML file and prints. It must
    not ask for an EarthRanger endpoint or credentials it never uses."""
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "cusuco",
            "--smart-language",
            "es",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Event types" in result.output
    assert "CA: cusuco" in result.output


def test_inspect_datamodel_config_needs_no_earthranger_block(tmp_path):
    """GH #55: the same holds with --config. A config that carries only the
    SMART settings is enough, and its language still reaches the parser."""
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(
        "smart:\n"
        "  endpoint: ''\n"
        "  login: ''\n"
        "  password: ''\n"
        "  use_language_code: es\n"
    )

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "inspect-datamodel",
            "--config",
            str(config_file),
            "--from-file",
            str(dm_file),
            "--ca-identifier",
            "cusuco",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "n/a" not in result.output


def test_inspect_datamodel_config_keeps_earthranger_settings_without_credentials(
    tmp_path,
):
    """A config with an earthranger block and no token still supplies the
    settings inspect does read, such as the event type version."""
    dm_file = tmp_path / "dm.xml"
    dm_file.write_text(_spanish_only_dm_xml())
    config_file = tmp_path / "sync.yaml"
    config_file.write_text(
        "smart:\n"
        "  endpoint: ''\n"
        "  login: ''\n"
        "  password: ''\n"
        "  use_language_code: es\n"
        "earthranger:\n"
        "  event_type_version: v1\n"
    )

    runner = CliRunner()
    with patch("er_smart_sync.smart_to_er.build_event_types") as build_v1:
        build_v1.return_value = []
        result = runner.invoke(
            main,
            [
                "inspect-datamodel",
                "--config",
                str(config_file),
                "--from-file",
                str(dm_file),
                "--ca-identifier",
                "cusuco",
            ],
        )
    assert result.exit_code == 0, result.output
    assert build_v1.called


def test_list_cas_needs_no_earthranger_settings(monkeypatch):
    """list-cas talks to SMART only."""
    captured: dict = {}
    _capture_smart_client_kwargs(monkeypatch, captured)

    runner = CliRunner()
    result = runner.invoke(
        main, ["list-cas", "--smart-api", "https://smart.example.org/server"]
    )
    assert result.exit_code == 0, result.output
    assert captured["api"] == "https://smart.example.org/server"


def test_validate_config_still_requires_earthranger_settings():
    """The commands that do reach EarthRanger keep the check."""
    runner = CliRunner()
    result = runner.invoke(
        main, ["validate-config", "--smart-api", "https://smart.example.org/server"]
    )
    assert result.exit_code != 0
    assert "--er-endpoint" in result.output


def _preflight_args():
    return [
        "patrol-preflight",
        "--bundle",
        str(_pd_fixture()),
        "--er-endpoint",
        "x.pamdas.org",
        "--er-token",
        "t",
    ]


def test_event_type_set_option_is_parsed():
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import PreflightReport

    report = PreflightReport(
        findings=[],
        context={"conservation_area": {"id": "SMART", "name": "Demo"}, "patrols": 5},
    )
    with (
        patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
        patch("er_smart_sync.cli.run_preflight", return_value=report) as run,
    ):
        ok = CliRunner().invoke(
            main,
            _preflight_args()
            + ["--event-type-set", "base", "--event-type-set", "AA-11=herders"],
        )
    assert ok.exit_code == 0, ok.output
    assert run.call_args.kwargs["event_type_sets"] == (
        EventTypeSet(None, "base"),
        EventTypeSet("AA-11", "herders"),
    )
    assert run.call_args.kwargs["event_type_prefix"] is None


def test_event_type_set_and_prefix_are_refused_together():
    for command in ("patrol-preflight", "import-patrols"):
        args = [command] + _preflight_args()[1:]
        with patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()):
            bad = CliRunner().invoke(
                main,
                args + ["--event-type-set", "base", "--event-type-prefix", "base"],
            )
        assert bad.exit_code == 2 and "--event-type-set" in bad.output, bad.output
    with patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()):
        bad = CliRunner().invoke(main, _preflight_args() + ["--event-type-set", "=x"])
    assert bad.exit_code == 2 and "CM_UUID=PREFIX" in bad.output


def test_what_history_to_leave_out_is_parsed():
    from er_smart_sync.event_type_routes import EventTypeSet
    from er_smart_sync.preflight import PreflightReport

    report = PreflightReport(
        findings=[],
        context={"conservation_area": {"id": "SMART", "name": "Demo"}, "patrols": 5},
    )
    with (
        patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()),
        patch("er_smart_sync.cli.run_preflight", return_value=report) as run,
    ):
        ok = CliRunner().invoke(
            main,
            _preflight_args()
            + ["--event-type-set", "base", "--event-type-set", "AA-11=herders"]
            + ["--skip-model", "cc33", "--skip-category", "water."]
            + ["--skip-category", "aa11=boma.", "--skip-category", "aa11=den."],
        )
    assert ok.exit_code == 0, ok.output
    assert run.call_args.kwargs["event_type_sets"] == (
        EventTypeSet(None, "base", frozenset({"water."})),
        EventTypeSet("AA-11", "herders", frozenset({"boma.", "den."})),
    )
    assert run.call_args.kwargs["skip_models"] == ("cc33",)
    for extra, said in (
        (["--skip-model", "cc33"], "--event-type-set"),
        (["--event-type-set", "base", "--skip-category", "zz99=boma."], "zz99"),
    ):
        with patch("er_smart_sync.cli._make_er_client", return_value=MagicMock()):
            bad = CliRunner().invoke(main, _preflight_args() + extra)
        assert bad.exit_code == 2 and said in bad.output, bad.output
