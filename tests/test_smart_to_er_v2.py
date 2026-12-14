"""Tests for er_smart_sync.smart_to_er_v2."""

from __future__ import annotations

import pytest

from er_smart_sync.smart_to_er_v2 import ERV2EventType, build_event_types_v2

CA_UUID = "ca-1234"
CA_ID = "FOASF"


def _attr(
    key: str, type_: str, *, display: str | None = None, options: list | None = None
):
    return {
        "key": key,
        "type": type_,
        "isrequired": False,
        "display": display or key,
        "options": options,
    }


def _option(key: str, display: str | None = None):
    return {"key": key, "display": display or key, "isActive": True}


def _category(
    path: str,
    *,
    display: str | None = None,
    attributes: list | None = None,
    is_active: bool = True,
    is_multiple: bool = False,
    hkey_path: str | None = None,
):
    return {
        "path": path,
        "hkeyPath": hkey_path or path,
        "display": display or path,
        "is_multiple": is_multiple,
        "is_active": is_active,
        "attributes": attributes or [],
    }


def _cat_attr(key: str, *, is_active: bool = True):
    return {"key": key, "is_active": is_active}


# ── ERV2EventType model ───────────────────────────────────────────


def test_er_v2_event_type_serializes_schema_as_dict():
    et = ERV2EventType(
        value="v",
        display="V",
        category="cat",
        event_schema={"json": {}, "ui": {}},  # ty: ignore[unknown-argument]
    )
    payload = et.dict(by_alias=True, exclude_none=True)
    assert payload["schema"] == {"json": {}, "ui": {}}
    assert "event_schema" not in payload


def test_er_v2_event_type_minimal():
    et = ERV2EventType(value="v", display="V", category="cat")
    payload = et.dict(by_alias=True, exclude_none=True)
    assert payload["value"] == "v"
    assert payload["display"] == "V"
    assert payload["category"] == "cat"
    assert payload["is_active"] is True
    assert payload["readonly"] is False


# ── build_event_types_v2 — empty input ────────────────────────────


def test_empty_data_model_yields_no_event_types():
    result = build_event_types_v2(
        dm={"categories": [], "attributes": []},
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
    )
    assert result == []


# ── Scalar type mapping ─────────────────────────────────────────


@pytest.mark.parametrize(
    "smart_type,expected_json,expected_ui",
    [
        ("TEXT", {"type": "string"}, {"type": "TEXT", "inputType": "SHORT_TEXT"}),
        ("NUMERIC", {"type": "number"}, {"type": "NUMERIC"}),
        ("BOOLEAN", {"type": "boolean"}, {"type": "BOOLEAN"}),
        ("DATE", {"type": "string", "format": "date"}, {"type": "DATE_TIME"}),
        ("TIME", {"type": "string", "format": "time"}, {"type": "DATE_TIME"}),
        ("DATETIME", {"type": "string", "format": "date-time"}, {"type": "DATE_TIME"}),
        (
            "ATTACHMENT",
            {"type": "string", "format": "uri"},
            {
                "type": "ATTACHMENT",
                "allowableFileTypes": ["audio", "document", "image", "video"],
            },
        ),
    ],
)
def test_scalar_attribute_mapping(smart_type, expected_json, expected_ui):
    dm = {
        "categories": [
            _category("incidents", attributes=[_cat_attr("field1")]),
        ],
        "attributes": [_attr("field1", smart_type, display="Field One")],
    }

    result = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)

    assert len(result) == 1
    et = result[0]
    schema = et.event_schema
    assert schema is not None

    json_props = schema["json"]["properties"]["field1"]
    for k, v in expected_json.items():
        assert json_props[k] == v
    assert json_props["title"] == "Field One"
    # New: every property has description and deprecated.
    assert json_props["description"] == ""
    assert json_props["deprecated"] is False  # active attribute

    ui_field = schema["ui"]["fields"]["field1"]
    for k, v in expected_ui.items():
        assert ui_field[k] == v
    # UI fields no longer carry inputType for DATE_TIME types.
    if expected_ui["type"] == "DATE_TIME":
        assert "inputType" not in ui_field
    assert ui_field["parent"] == "section-1"

    section = schema["ui"]["sections"]["section-1"]
    assert {"name": "field1", "type": "field"} in section["leftColumn"]
    assert schema["ui"]["order"] == ["section-1"]


def test_attachment_allowable_file_types_is_not_shared_across_calls():
    """Verify SCALAR_UI constant isn't mutated when ATTACHMENT properties are built."""
    from er_smart_sync.smart_to_er_v2 import SCALAR_UI

    original = list(SCALAR_UI["ATTACHMENT"]["allowableFileTypes"])

    dm = {
        "categories": [_category("c", attributes=[_cat_attr("f")])],
        "attributes": [_attr("f", "ATTACHMENT")],
    }
    result = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)
    # Mutate the returned list — must not affect the module constant.
    assert result[0].event_schema is not None
    result[0].event_schema["ui"]["fields"]["f"]["allowableFileTypes"].append("EVIL")
    assert SCALAR_UI["ATTACHMENT"]["allowableFileTypes"] == original


def test_envelope_top_level_keys():
    dm = {
        "categories": [_category("incidents", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    result = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)
    schema = result[0].event_schema
    assert schema is not None
    assert schema["json"]["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["json"]["type"] == "object"
    assert schema["json"]["unevaluatedProperties"] is False
    assert "additionalProperties" not in schema["json"]
    assert schema["json"]["required"] == []


def test_event_type_value_is_ca_scoped_and_lowercased():
    dm = {
        "categories": [_category("Incidents.Wildlife", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    result = build_event_types_v2(
        dm=dm, cm=None, ca_uuid="CA-WITH-CAPS", ca_identifier=CA_ID
    )
    # only leaf categories emit; here the only category IS a leaf
    assert len(result) == 1
    assert result[0].value == "ca-with-caps_incidents_wildlife"
    assert result[0].display == "Incidents.Wildlife"


# ── Choice/enum types ────────────────────────────────────────────


def test_choice_refs_shared_across_event_types():
    """Two event types using the same DM attribute reference one shared
    Choice.field in their schemas (per-CA scope, dm-prefixed)."""
    from er_smart_sync.choices import choice_scope_key, derive_shared_choice_field

    dm = {
        "categories": [
            _category("incidents", attributes=[_cat_attr("species")]),
            _category("wildlife", attributes=[_cat_attr("species")]),
        ],
        "attributes": [
            _attr("species", "LIST", options=[_option("lion")]),
        ],
    }
    ets = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)
    assert len(ets) == 2

    expected_field = derive_shared_choice_field(
        choice_scope_key(ca_uuid=CA_UUID, cm=None), "species"
    )
    for et in ets:
        assert "choices" not in et.event_schema["ui"]["fields"]["species"]
        assert et.event_schema["json"]["properties"]["species"]["anyOf"] == [
            {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_field}"}
        ]


def test_list_single_value_emits_anyof_ref_and_choice_list():
    from er_smart_sync.choices import choice_scope_key, derive_shared_choice_field

    dm = {
        "categories": [_category("c", attributes=[_cat_attr("color")])],
        "attributes": [
            _attr(
                "color",
                "LIST",
                display="Color",
                options=[_option("red", "Red"), _option("blue", "Blue")],
            )
        ],
    }
    schema = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
        choices_base_url="/api/v2.0/schemas",
    )[0].event_schema

    scope = choice_scope_key(ca_uuid=CA_UUID, cm=None)
    expected_field = derive_shared_choice_field(scope, "color")

    json_prop = schema["json"]["properties"]["color"]
    assert json_prop["type"] == "string"
    assert json_prop["title"] == "Color"
    assert json_prop["description"] == ""
    assert json_prop["deprecated"] is False
    assert json_prop["anyOf"] == [
        {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_field}"}
    ]
    # Inline enum must not be present.
    assert "enum" not in json_prop

    ui_field = schema["ui"]["fields"]["color"]
    assert ui_field["type"] == "CHOICE_LIST"
    assert ui_field["inputType"] == "DROPDOWN"
    assert ui_field["placeholder"] == ""
    assert ui_field["parent"] == "section-1"
    # das's CHOICE_LIST ui metaschema allows only these keys (and strips the
    # rest on save, so emitting more makes every re-run look changed); the
    # options come from the json half's $ref.
    assert set(ui_field) <= {
        "conditionalDependents",
        "inputType",
        "parent",
        "placeholder",
        "type",
    }


def test_list_on_multiple_category_is_single_select():
    """A category's ismultiple says its observation can repeat on a waypoint.
    It does not make a LIST attribute multi-select: only MLIST is, and the
    import writes one value for a LIST."""
    from er_smart_sync.choices import choice_scope_key, derive_shared_choice_field

    dm = {
        "categories": [
            _category("c", is_multiple=True, attributes=[_cat_attr("tags")]),
        ],
        "attributes": [
            _attr(
                "tags",
                "LIST",
                display="Tags",
                options=[_option("a"), _option("b")],
            )
        ],
    }
    schema = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
    )[0].event_schema

    scope = choice_scope_key(ca_uuid=CA_UUID, cm=None)
    expected_field = derive_shared_choice_field(scope, "tags")

    json_prop = schema["json"]["properties"]["tags"]
    assert json_prop == {
        "type": "string",
        "title": "Tags",
        "description": "",
        "deprecated": False,
        "anyOf": [{"$ref": f"/api/v2.0/schemas/choices.json?field={expected_field}"}],
    }

    ui_field = schema["ui"]["fields"]["tags"]
    assert ui_field["type"] == "CHOICE_LIST"
    assert ui_field["inputType"] == "DROPDOWN"
    assert ui_field["parent"] == "section-1"


def test_mlist_on_multiple_category_is_multi_select():
    dm = {
        "categories": [
            _category("c", is_multiple=True, attributes=[_cat_attr("tags")]),
        ],
        "attributes": [_attr("tags", "MLIST", display="Tags", options=[_option("a")])],
    }
    schema = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)[
        0
    ].event_schema
    json_prop = schema["json"]["properties"]["tags"]
    assert json_prop["type"] == "array" and json_prop["uniqueItems"] is True


def test_mlist_emits_array_anyof_ref():
    from er_smart_sync.choices import choice_scope_key, derive_shared_choice_field

    dm = {
        "categories": [_category("c", attributes=[_cat_attr("species")])],
        "attributes": [
            _attr(
                "species",
                "MLIST",
                display="Species",
                options=[_option("lion"), _option("zebra")],
            )
        ],
    }
    schema = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
    )[0].event_schema

    scope = choice_scope_key(ca_uuid=CA_UUID, cm=None)
    expected_field = derive_shared_choice_field(scope, "species")

    json_prop = schema["json"]["properties"]["species"]
    assert json_prop["type"] == "array"
    assert json_prop["uniqueItems"] is True
    assert json_prop["items"]["anyOf"] == [
        {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_field}"}
    ]
    assert schema["ui"]["fields"]["species"]["type"] == "CHOICE_LIST"


def test_tree_flattens_to_leaf_options():
    """TREE flattening still happens at the builder; choices module emits the leaves."""
    from er_smart_sync.choices import choice_scope_key, derive_shared_choice_field

    dm = {
        "categories": [_category("c", attributes=[_cat_attr("region")])],
        "attributes": [
            _attr(
                "region",
                "TREE",
                display="Region",
                options=[
                    _option("africa"),
                    _option("africa.kenya"),
                    _option("africa.kenya.nairobi"),
                    _option("africa.tanzania"),
                ],
            )
        ],
    }
    schema = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)[
        0
    ].event_schema

    scope = choice_scope_key(ca_uuid=CA_UUID, cm=None)
    expected_field = derive_shared_choice_field(scope, "region")

    json_prop = schema["json"]["properties"]["region"]
    assert json_prop["anyOf"] == [
        {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_field}"}
    ]
    # TREE acts like LIST-single for v2 schema: emits anyOf, not array.
    assert json_prop["type"] == "string"
    assert schema["ui"]["fields"]["region"]["type"] == "CHOICE_LIST"
    assert schema["ui"]["fields"]["region"]["inputType"] == "DROPDOWN"


def test_cm_deactivates_all_options_still_emits_choice_list():
    """When a CM marks every option of a LIST attribute as inactive,
    the v2 builder must still emit a CHOICE_LIST referencing the
    choices via $ref. Falling back to plain TEXT would change the
    field's wire type and break tenants that have historical events
    stored under the choice schema. Inactive options remain in the
    choices module's upsert (with is_active=False)."""
    from er_smart_sync.choices import choice_scope_key, derive_shared_choice_field

    dm = {
        "categories": [_category("c", attributes=[_cat_attr("color")])],
        "attributes": [
            _attr(
                "color",
                "LIST",
                display="Color",
                options=[
                    _option("red"),
                    _option("blue"),
                ],
            )
        ],
    }
    cm = {
        "cm_uuid": "cm-1",
        "categories": [_category("c", attributes=[_cat_attr("color")])],
        "attributes": [
            {
                "key": "color",
                "options": [
                    {"key": "red", "isActive": False},
                    {"key": "blue", "isActive": False},
                ],
            }
        ],
    }
    schema = build_event_types_v2(dm=dm, cm=cm, ca_uuid=CA_UUID, ca_identifier=CA_ID)[
        0
    ].event_schema

    scope = choice_scope_key(ca_uuid=CA_UUID, cm=cm)
    expected_field = derive_shared_choice_field(scope, "color")

    json_prop = schema["json"]["properties"]["color"]
    # Still CHOICE_LIST with anyOf $ref — NOT a plain string/TEXT fallback.
    assert json_prop["type"] == "string"
    assert json_prop["anyOf"] == [
        {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_field}"}
    ]
    ui_field = schema["ui"]["fields"]["color"]
    assert ui_field["type"] == "CHOICE_LIST"
    assert ui_field["inputType"] == "DROPDOWN"
    assert "choices" not in ui_field


def test_inactive_attribute_marked_deprecated_and_kept_in_section():
    dm = {
        "categories": [
            _category(
                "c",
                attributes=[
                    _cat_attr("active_attr", is_active=True),
                    _cat_attr("retired_attr", is_active=False),
                ],
            )
        ],
        "attributes": [
            _attr("active_attr", "TEXT", display="Active"),
            _attr("retired_attr", "TEXT", display="Retired"),
        ],
    }
    schema = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)[
        0
    ].event_schema

    # Both have `deprecated`; only the inactive one is True.
    assert schema["json"]["properties"]["retired_attr"]["deprecated"] is True
    assert schema["json"]["properties"]["active_attr"]["deprecated"] is False

    # Both fields still listed in the form section
    leftCol = schema["ui"]["sections"]["section-1"]["leftColumn"]
    names = [item["name"] for item in leftCol]
    assert "active_attr" in names
    assert "retired_attr" in names


# ── Configurable-model overlay ────────────────────────────────────


def test_configurable_model_event_type_value_includes_cm_uuid():
    dm = {
        "categories": [_category("Wildlife", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    cm = {
        "cm_uuid": "abcd-cm",
        "categories": [
            _category("Wildlife", attributes=[_cat_attr("a")], hkey_path="Wildlife")
        ],
        "attributes": [],
    }
    result = build_event_types_v2(dm=dm, cm=cm, ca_uuid="ca-1", ca_identifier=CA_ID)
    assert result[0].value == "ca-1_abcd-cm_wildlife"


def test_event_type_category_is_settable_post_build():
    dm = {
        "categories": [_category("c", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    et = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)[0]
    et.category = "foasf"
    payload = et.dict(by_alias=True, exclude_none=True)
    assert payload["category"] == "foasf"


def test_build_event_types_v2_accepts_choices_base_url():
    """The builder takes choices_base_url to construct $ref URLs."""
    dm = {
        "categories": [_category("c", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    # Should not raise on the kwarg.
    result = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
        choices_base_url="/custom/v2/schemas",
    )
    assert len(result) == 1


def test_build_event_types_v2_choices_base_url_defaults():
    """Default choices_base_url is /api/v2.0/schemas (parameter is optional)."""
    dm = {
        "categories": [_category("c", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    # Calling without choices_base_url must still succeed.
    result = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
    )
    assert len(result) == 1


def test_ui_envelope_has_required_keys():
    """ui must have fields, headers, order, sections per the v2 meta-schema."""
    dm = {
        "categories": [_category("c", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    schema = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)[
        0
    ].event_schema

    ui = schema["ui"]
    assert "fields" in ui
    assert ui["headers"] == {}
    assert ui["order"] == ["section-1"]
    assert "sections" in ui


def test_ui_section_has_required_keys():
    """section-1 must have columns, isActive, leftColumn, rightColumn."""
    dm = {
        "categories": [_category("c", attributes=[_cat_attr("a")])],
        "attributes": [_attr("a", "TEXT")],
    }
    schema = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)[
        0
    ].event_schema

    section = schema["ui"]["sections"]["section-1"]
    assert section["columns"] == 1
    assert section["isActive"] is True
    assert isinstance(section["leftColumn"], list)
    assert section["rightColumn"] == []


def test_ui_field_has_parent():
    """Every ui field block must have parent='section-1'."""
    dm = {
        "categories": [_category("c", attributes=[_cat_attr("a"), _cat_attr("b")])],
        "attributes": [
            _attr("a", "TEXT"),
            _attr("b", "NUMERIC"),
        ],
    }
    schema = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)[
        0
    ].event_schema

    for field_name, field_block in schema["ui"]["fields"].items():
        assert field_block.get("parent") == "section-1", (
            f"ui.fields[{field_name}] missing parent='section-1'"
        )


def test_build_event_types_v2_skips_inactive_non_cm_categories():
    """Inactive leaf categories without a CM produce no event type at all."""
    dm = {
        "categories": [
            _category("c", attributes=[_cat_attr("a")], is_active=False),
        ],
        "attributes": [_attr("a", "TEXT")],
    }
    result = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
    )
    assert result == []


def test_snapshot_full_mix_of_types():
    """Single event type with every supported SMART attribute type."""
    from er_smart_sync.choices import choice_scope_key, derive_shared_choice_field

    dm = {
        "categories": [
            _category(
                "incidents",
                attributes=[
                    _cat_attr("title"),
                    _cat_attr("count"),
                    _cat_attr("confirmed"),
                    _cat_attr("when_date"),
                    _cat_attr("photo"),
                    _cat_attr("species"),
                    _cat_attr("tags"),
                    _cat_attr("region"),
                    _cat_attr("legacy_field", is_active=False),
                ],
            ),
        ],
        "attributes": [
            _attr("title", "TEXT", display="Title"),
            _attr("count", "NUMERIC", display="Count"),
            _attr("confirmed", "BOOLEAN", display="Confirmed"),
            _attr("when_date", "DATE", display="When"),
            _attr("photo", "ATTACHMENT", display="Photo"),
            _attr(
                "species",
                "LIST",
                display="Species",
                options=[_option("lion", "Lion"), _option("zebra", "Zebra")],
            ),
            _attr(
                "tags", "MLIST", display="Tags", options=[_option("a"), _option("b")]
            ),
            _attr(
                "region",
                "TREE",
                display="Region",
                options=[
                    _option("africa"),
                    _option("africa.kenya"),
                    _option("africa.kenya.nairobi"),
                    _option("africa.tanzania"),
                ],
            ),
            _attr("legacy_field", "TEXT", display="Legacy"),
        ],
    }
    result = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid="ca-snap",
        ca_identifier="SNAP",
        choices_base_url="/api/v2.0/schemas",
    )

    assert len(result) == 1
    schema = result[0].event_schema

    # Top-level json envelope
    assert schema["json"]["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["json"]["type"] == "object"
    assert schema["json"]["unevaluatedProperties"] is False
    assert schema["json"]["required"] == []

    # Top-level ui envelope
    assert schema["ui"]["headers"] == {}
    assert schema["ui"]["order"] == ["section-1"]
    section = schema["ui"]["sections"]["section-1"]
    assert section["columns"] == 1
    assert section["isActive"] is True
    assert section["rightColumn"] == []
    # All 9 fields appear in leftColumn
    leftcol_names = [item["name"] for item in section["leftColumn"]]
    for k in (
        "title",
        "count",
        "confirmed",
        "when_date",
        "photo",
        "species",
        "tags",
        "region",
        "legacy_field",
    ):
        assert k in leftcol_names

    # Spot-check every property carries description + deprecated.
    for key, prop in schema["json"]["properties"].items():
        assert "description" in prop, f"{key} missing description"
        assert "deprecated" in prop, f"{key} missing deprecated"

    # Specific shape checks
    assert schema["json"]["properties"]["title"]["type"] == "string"
    assert schema["json"]["properties"]["count"]["type"] == "number"
    assert schema["json"]["properties"]["confirmed"]["type"] == "boolean"
    assert schema["json"]["properties"]["when_date"]["format"] == "date"
    assert schema["json"]["properties"]["photo"]["format"] == "uri"
    assert schema["json"]["properties"]["legacy_field"]["deprecated"] is True

    # Choice attribute uses anyOf $ref
    scope = choice_scope_key(ca_uuid="ca-snap", cm=None)
    expected_species_field = derive_shared_choice_field(scope, "species")
    expected_tags_field = derive_shared_choice_field(scope, "tags")
    assert schema["json"]["properties"]["species"]["anyOf"] == [
        {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_species_field}"}
    ]
    assert schema["json"]["properties"]["tags"]["type"] == "array"
    assert schema["json"]["properties"]["tags"]["uniqueItems"] is True
    assert schema["json"]["properties"]["tags"]["items"]["anyOf"] == [
        {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_tags_field}"}
    ]

    # TREE attribute: flattens to leaves and uses anyOf $ref like LIST single
    expected_region_field = derive_shared_choice_field(scope, "region")
    assert schema["json"]["properties"]["region"]["type"] == "string"
    assert schema["json"]["properties"]["region"]["anyOf"] == [
        {"$ref": f"/api/v2.0/schemas/choices.json?field={expected_region_field}"}
    ]
    assert schema["ui"]["fields"]["region"]["type"] == "CHOICE_LIST"

    # All ui fields have parent
    for key, ui_block in schema["ui"]["fields"].items():
        assert ui_block.get("parent") == "section-1", f"ui.fields[{key}] missing parent"

    # Scalar ui types
    assert schema["ui"]["fields"]["title"]["type"] == "TEXT"
    assert schema["ui"]["fields"]["count"]["type"] == "NUMERIC"
    assert schema["ui"]["fields"]["confirmed"]["type"] == "BOOLEAN"
    assert schema["ui"]["fields"]["when_date"]["type"] == "DATE_TIME"
    assert schema["ui"]["fields"]["photo"]["type"] == "ATTACHMENT"
    assert schema["ui"]["fields"]["species"]["type"] == "CHOICE_LIST"
    assert schema["ui"]["fields"]["tags"]["type"] == "CHOICE_LIST"


def test_inactive_choice_attribute_marked_deprecated():
    """Inactive LIST attributes get deprecated:True (the choice path's hardcoded
    False baseline is correctly overwritten by _build_field_blocks)."""
    dm = {
        "categories": [
            _category(
                "c",
                attributes=[
                    _cat_attr("species", is_active=False),
                ],
            )
        ],
        "attributes": [
            _attr(
                "species",
                "LIST",
                display="Species",
                options=[_option("lion", "Lion")],
            ),
        ],
    }
    schema = build_event_types_v2(
        dm=dm,
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
    )[0].event_schema

    json_prop = schema["json"]["properties"]["species"]
    assert json_prop["deprecated"] is True
    # The anyOf $ref is still present (deprecated attr stays in the schema).
    assert "anyOf" in json_prop


# ── Variant-group detection ───────────────────────────────────────


def test_group_by_hkey_singletons_and_groups():
    from smartconnect.models import Category

    from er_smart_sync.smart_to_er_v2 import _group_by_hkey

    cats = [
        Category(path="a", hkeyPath="x", display="A", id="1"),
        Category(path="b", hkeyPath="y", display="B1", id="2"),
        Category(path="c", hkeyPath="y", display="B2", id="3"),
    ]
    groups = _group_by_hkey(cats)
    assert list(groups.keys()) == ["x", "y"]  # insertion order preserved
    assert len(groups["x"]) == 1
    assert [c.id for c in groups["y"]] == ["2", "3"]  # member order preserved


def test_variant_disambiguator_is_stable_and_readable():
    from smartconnect.models import Category

    from er_smart_sync.smart_to_er_v2 import _variant_disambiguator

    cat = Category(
        path="c",
        hkeyPath="animals.carcass",
        display="Large Predator Carcass",
        id="node-1",
    )
    out = _variant_disambiguator(cat)
    assert out.startswith("large_predator_carcass_")
    assert _variant_disambiguator(cat) == out  # deterministic
    # 8-hex node-id suffix
    assert len(out.rsplit("_", 1)[-1]) == 8


def test_variant_disambiguator_missing_id_falls_back(caplog):
    from smartconnect.models import Category

    from er_smart_sync.smart_to_er_v2 import _variant_disambiguator

    cat = Category(
        path="c", hkeyPath="animals.carcass", display="Large Predator Carcass", id=None
    )
    with caplog.at_level("WARNING"):
        out = _variant_disambiguator(cat)
    assert out == "large_predator_carcass"
    assert any("no id" in r.message.lower() for r in caplog.records)


def test_build_one_appends_value_disambiguator():
    from smartconnect.models import Attribute, Category

    from er_smart_sync.smart_to_er_v2 import _build_one

    cat = Category(
        path="carcass",
        hkeyPath="animals.carcass",
        display="Large Predator Carcass",
        id="n1",
        attributes=[{"key": "age"}],
    )
    attrs = [Attribute(key="age", type="NUMERIC", display="Age")]
    et = _build_one(
        cat=cat,
        cats=[cat],
        cat_paths=["carcass"],
        attributes=attrs,
        attribute_configs=None,
        ca_uuid="ca1",
        cm={"cm_uuid": "cm1"},
        value_disambiguator="large_predator_carcass_a1b2c3d4",
    )
    assert et is not None
    assert et.value == "ca1_cm1_animals_carcass_large_predator_carcass_a1b2c3d4"


# ── build_event_types_v2 split / grouping ─────────────────────────


def test_build_event_types_v2_split_emits_one_per_variant():
    from er_smart_sync.smart_to_er_v2 import build_event_types_v2

    cm = {
        "cm_uuid": "cm1",
        "categories": [
            {
                "path": "carcass.lp",
                "hkeyPath": "animals.carcass",
                "display": "Large Predator Carcass",
                "id": "n1",
                "attributes": [{"key": "age"}],
            },
            {
                "path": "carcass.sp",
                "hkeyPath": "animals.carcass",
                "display": "Small Predator Carcass",
                "id": "n2",
                "attributes": [{"key": "age"}],
            },
        ],
        "attributes": [],
    }
    dm = {"attributes": [{"key": "age", "type": "NUMERIC", "display": "Age"}]}
    ets = build_event_types_v2(
        dm=dm, cm=cm, ca_uuid="ca1", ca_identifier="CA", cm_variant_mode="split"
    )
    values = sorted(e.value for e in ets)
    assert len(values) == 2
    assert all(v.startswith("ca1_cm1_animals_carcass_") for v in values)
    assert values[0] != values[1]


def test_build_event_types_v2_singleton_unchanged():
    from er_smart_sync.smart_to_er_v2 import build_event_types_v2

    cm = {
        "cm_uuid": "cm1",
        "categories": [
            {
                "path": "incident",
                "hkeyPath": "incidents.report",
                "display": "Report",
                "id": "n9",
                "attributes": [{"key": "age"}],
            },
        ],
        "attributes": [],
    }
    dm = {"attributes": [{"key": "age", "type": "NUMERIC", "display": "Age"}]}
    ets = build_event_types_v2(
        dm=dm, cm=cm, ca_uuid="ca1", ca_identifier="CA", cm_variant_mode="split"
    )
    assert len(ets) == 1
    assert ets[0].value == "ca1_cm1_incidents_report"  # no disambiguator for singletons


# ── Consolidate mode ──────────────────────────────────────────────


def test_build_consolidated_emits_discriminator_and_conditional_sections():
    from er_smart_sync.smart_to_er_v2 import build_event_types_v2

    cm = {
        "cm_uuid": "cm1",
        "categories": [
            {
                "path": "carcass.lp",
                "hkeyPath": "animals.carcass",
                "display": "Large Predator Carcass",
                "id": "n1",
                "attributes": [{"key": "age"}],
            },
            {
                "path": "carcass.sp",
                "hkeyPath": "animals.carcass",
                "display": "Small Predator Carcass",
                "id": "n2",
                "attributes": [{"key": "lc"}],
            },
        ],
        "attributes": [],
    }
    dm = {
        "attributes": [
            {"key": "age", "type": "NUMERIC", "display": "Age"},
            {"key": "lc", "type": "NUMERIC", "display": "Large Carnivore"},
        ]
    }
    ets = build_event_types_v2(
        dm=dm, cm=cm, ca_uuid="ca1", ca_identifier="CA", cm_variant_mode="consolidate"
    )
    assert len(ets) == 1
    et = ets[0]
    assert et.value == "ca1_cm1_animals_carcass"
    assert et.display == "Carcass"
    schema = et.event_schema
    ui = schema["ui"]
    # one section per variant + the discriminator section
    assert len(ui["sections"]) == 3
    assert ui["order"][0] == "section-1"
    # discriminator field present and required
    disc = next(k for k in schema["json"]["properties"] if k.endswith("_variant"))
    assert disc in schema["json"]["required"]
    # each variant section carries an IS_EXACTLY condition on the discriminator
    variant_sections = [s for sid, s in ui["sections"].items() if sid != "section-1"]
    for s in variant_sections:
        cond = s["conditions"][0]
        assert cond["operator"] == "IS_EXACTLY"
        assert cond["field"] == disc
        assert cond["id"].startswith("condition-")
    # discriminator field lists the variant sections as conditionalDependents
    dep = ui["fields"][disc]["conditionalDependents"]
    assert set(dep) == {sid for sid in ui["sections"] if sid != "section-1"}
    # variant attribute fields are namespaced (e.g. section_2_age) and
    # re-parented to their own section (not the default section-1), so
    # conditional visibility actually hides them.
    field_keys = [k for k in ui["fields"] if k.endswith("_age") or k.endswith("_lc")]
    assert len(field_keys) == 2, (
        f"expected 2 namespaced variant fields, got {field_keys}"
    )
    for fk in field_keys:
        assert ui["fields"][fk]["parent"] != "section-1", (
            f"expected {fk} re-parented away from section-1"
        )
        # Each namespaced key must also appear in the JSON schema properties.
        assert fk in schema["json"]["properties"], (
            f"namespaced key {fk!r} missing from json.properties"
        )
    parents = {ui["fields"][fk]["parent"] for fk in field_keys}
    assert len(parents) == 2, f"expected 2 distinct parent sections, got {parents}"


def test_build_consolidated_handles_shared_attribute_across_variants():
    """When two variants share an attribute key, the consolidate builder must
    namespace per variant to avoid property-key collision."""
    from er_smart_sync.smart_to_er_v2 import build_event_types_v2

    cm = {
        "cm_uuid": "cm1",
        "categories": [
            {
                "path": "carcass.lp",
                "hkeyPath": "animals.carcass",
                "display": "Large Predator Carcass",
                "id": "n1",
                "attributes": [{"key": "age"}],
            },
            {
                "path": "carcass.sp",
                "hkeyPath": "animals.carcass",
                "display": "Small Predator Carcass",
                "id": "n2",
                "attributes": [{"key": "age"}],
            },  # SAME attribute key
        ],
        "attributes": [],
    }
    dm = {"attributes": [{"key": "age", "type": "NUMERIC", "display": "Age"}]}
    ets = build_event_types_v2(
        dm=dm, cm=cm, ca_uuid="ca1", ca_identifier="CA", cm_variant_mode="consolidate"
    )
    assert len(ets) == 1
    props = ets[0].event_schema["json"]["properties"]
    fields = ets[0].event_schema["ui"]["fields"]
    # Both variants' "age" fields must coexist as distinct properties.
    age_keys = [k for k in props if k.endswith("_age")]
    assert len(age_keys) == 2, f"expected 2 namespaced age fields, got {age_keys}"
    # And they live in different sections.
    parents = {fields[k]["parent"] for k in age_keys}
    assert len(parents) == 2, f"expected 2 distinct parents, got {parents}"


def test_consolidate_condition_value_matches_shortened_choice_option_value():
    """Regression: when a variant display sanitizes to >100 chars, the
    ChoiceSet option value is hash-shortened. The schema's IS_EXACTLY
    condition value MUST receive the same shortening, or ER's rjsf
    renderer will never satisfy the condition and the section stays hidden."""
    from er_smart_sync.choices import build_choice_sets
    from er_smart_sync.smart_to_er_v2 import build_event_types_v2

    long_a = "Large Predator " + "Carcass " * 15  # ~135 chars after sanitize
    long_b = "Small Predator " + "Carcass " * 15
    cm = {
        "cm_uuid": "cm1",
        "categories": [
            {
                "path": "carcass.lp",
                "hkeyPath": "animals.carcass",
                "display": long_a,
                "id": "n1",
                "attributes": [{"key": "age"}],
            },
            {
                "path": "carcass.sp",
                "hkeyPath": "animals.carcass",
                "display": long_b,
                "id": "n2",
                "attributes": [{"key": "age"}],
            },
        ],
        "attributes": [],
    }
    dm = {"attributes": [{"key": "age", "type": "NUMERIC", "display": "Age"}]}

    ets = build_event_types_v2(
        dm=dm, cm=cm, ca_uuid="ca1", ca_identifier="CA", cm_variant_mode="consolidate"
    )
    sets = build_choice_sets(dm=dm, cm=cm, ca_uuid="ca1", cm_variant_mode="consolidate")

    assert len(ets) == 1
    ui = ets[0].event_schema["ui"]
    discriminator = next(
        k for k in ets[0].event_schema["json"]["properties"] if k.endswith("_variant")
    )
    disc_set = next(s for s in sets if s.field == discriminator)
    option_values = {o.value for o in disc_set.options}

    # Every variant section's condition value must be in the ChoiceSet's
    # option values — otherwise the condition can never match.
    for sid, section in ui["sections"].items():
        if sid == "section-1":
            continue
        cond_value = section["conditions"][0]["value"]
        assert cond_value in option_values, (
            f"Condition value {cond_value!r} not in ChoiceSet option "
            f"values {option_values!r} — IS_EXACTLY will never match"
        )


def test_consolidate_schema_matches_meta_schema_constraints():
    """Structural guard: consolidate schema is accepted by ER's v2 meta-schema.

    Validates that section-id, condition-id, operator set, and field references
    all satisfy the v2 meta-schema constraints.
    """
    import re

    from er_smart_sync.smart_to_er_v2 import build_event_types_v2

    cm = {
        "cm_uuid": "cm1",
        "categories": [
            {
                "path": "carcass.lp",
                "hkeyPath": "animals.carcass",
                "display": "Large Predator Carcass",
                "id": "n1",
                "attributes": [{"key": "age"}],
            },
            {
                "path": "carcass.sp",
                "hkeyPath": "animals.carcass",
                "display": "Small Predator Carcass",
                "id": "n2",
                "attributes": [{"key": "age"}],
            },
        ],
        "attributes": [],
    }
    dm = {"attributes": [{"key": "age", "type": "NUMERIC", "display": "Age"}]}
    et = build_event_types_v2(
        dm=dm, cm=cm, ca_uuid="ca1", ca_identifier="CA", cm_variant_mode="consolidate"
    )[0]
    ui = et.event_schema["ui"]

    section_id = re.compile(r"^section-[A-Za-z0-9_-]+$")
    condition_id = re.compile(r"^condition-.+$")

    # Every order entry is a real section
    assert set(ui["order"]) == set(ui["sections"].keys())
    for sid, section in ui["sections"].items():
        assert section_id.match(sid), f"section id {sid!r} doesn't match pattern"
        for cond in section.get("conditions", []):
            assert condition_id.match(cond["id"]), (
                f"condition id {cond['id']!r} doesn't match pattern"
            )
            assert cond["operator"] in {
                "CONTAINS",
                "IS_EMPTY",
                "IS_NOT_EMPTY",
                "IS_EXACTLY",
                "IS_CONTAINED_BY",
                "IS_NOT_CONTAINED_BY",
            }, f"unknown operator {cond['operator']!r}"
            assert cond["field"] in et.event_schema["json"]["properties"], (
                f"condition field {cond['field']!r} not in json.properties"
            )
    # conditionalDependents reference real sections
    for fname, field in ui["fields"].items():
        for dep in field.get("conditionalDependents", []):
            assert dep in ui["sections"], (
                f"field {fname!r} conditionalDependents references {dep!r}"
                " which is not in sections"
            )


def test_leaf_override_of_inherited_attribute_appears_once():
    """A leaf category re-declaring an inherited attribute (SMART's per-leaf
    override, e.g. isactive=false to disable it) must yield ONE field entry,
    with the leaf's own declaration winning.

    Regression: the key landed twice in section-1.leftColumn (ER rejects
    non-unique elements) and the inherited active entry overwrote the leaf's
    disabled override.
    """
    dm = {
        "categories": [
            _category("threats", attributes=[_cat_attr("response")]),
            _category(
                "threats.fire",
                attributes=[_cat_attr("response", is_active=False)],
            ),
        ],
        "attributes": [
            _attr("response", "TEXT", display="Response"),
        ],
    }
    ets = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)
    assert len(ets) == 1  # only the leaf becomes an event type
    schema = ets[0].event_schema
    left = [e["name"] for e in schema["ui"]["sections"]["section-1"]["leftColumn"]]
    assert left == ["response"]
    # The leaf's isactive=false override wins over the inherited active entry.
    assert schema["json"]["properties"]["response"]["deprecated"] is True


# ── observed parent / inactive categories ──────────────────────────


def _observed_dm():
    return {
        "categories": [
            _category("animals", attributes=[_cat_attr("species")]),
            _category("animals.sign", attributes=[_cat_attr("age")]),
            _category("animals.sign.dung"),
            _category("animals.rocks", attributes=[_cat_attr("age")], is_active=False),
            _category("animals.gone", attributes=[_cat_attr("age")], is_active=False),
        ],
        "attributes": [
            _attr("species", "TEXT"),
            _attr("age", "TEXT"),
        ],
    }


def test_observed_parent_and_inactive_categories_get_inactive_event_types():
    ets = build_event_types_v2(
        dm=_observed_dm(),
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
        observed_categories={"animals.sign.", "animals.rocks.", "animals.sign.dung."},
    )
    by_value = {et.value.split("_", 1)[1]: et for et in ets}
    assert by_value["animals_sign_dung"].is_active is True
    for v in ("animals_sign", "animals_rocks"):
        et = by_value[v]
        assert et.is_active is False
        # a real schema: das has no schema-less v2 shape
        assert "age" in et.event_schema["json"]["properties"]
    # the parent also carries what it inherits
    assert "species" in by_value["animals_sign"].event_schema["json"]["properties"]
    # unobserved inactive and unobserved parent categories are still skipped
    assert "animals_gone" not in by_value and "animals" not in by_value


def test_no_observed_categories_keeps_todays_output():
    ets = build_event_types_v2(
        dm=_observed_dm(), cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID
    )
    assert [et.value.split("_", 1)[1] for et in ets] == ["animals_sign_dung"]


def _observed_choice_dm():
    return {
        "categories": [
            _category("a", attributes=[_cat_attr("species")]),
            _category("a.live", attributes=[_cat_attr("age")]),
            _category("a.retired", attributes=[_cat_attr("mineral")], is_active=False),
            _category("bare", is_active=False),
        ],
        "attributes": [
            _attr("species", "TEXT"),
            _attr("age", "TEXT"),
            _attr("mineral", "LIST", options=[_option("gold")]),
        ],
    }


def test_observed_category_choice_lists_are_built():
    """A LIST attribute only an observed inactive category uses still gets
    its choice set, so the inactive type's $ref resolves."""
    from er_smart_sync.choices import (
        build_choice_sets,
        choice_scope_key,
        derive_shared_choice_field,
    )

    dm = _observed_choice_dm()
    field = derive_shared_choice_field(
        choice_scope_key(ca_uuid=CA_UUID, cm=None), "mineral"
    )
    assert field not in {cs.field for cs in build_choice_sets(dm=dm, ca_uuid=CA_UUID)}
    sets = build_choice_sets(dm=dm, ca_uuid=CA_UUID, observed_categories={"a.retired."})
    assert field in {cs.field for cs in sets}


def test_observed_category_without_attributes_gets_an_empty_schema():
    ets = build_event_types_v2(
        dm=_observed_choice_dm(),
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
        observed_categories={"bare."},
    )
    (bare,) = [et for et in ets if et.value.endswith("_bare")]
    assert bare.is_active is False
    assert bare.event_schema["json"]["properties"] == {}
    assert bare.event_schema["ui"]["sections"]["section-1"]["leftColumn"] == []


def test_cm_push_adds_observed_categories_the_cm_lacks():
    """With a configurable model, observed categories the CM does not carry
    get inactive types under the CM's prefix and choice scope, so preflight
    and import-patrols find them next to the CM's own types."""
    from er_smart_sync.choices import (
        build_choice_sets,
        choice_scope_key,
        derive_shared_choice_field,
    )

    dm = _observed_choice_dm()
    cm = {
        "cm_uuid": "cm-1",
        "categories": [_category("a.live", attributes=[_cat_attr("age")])],
        "attributes": [],
    }
    observed = {"a.live.", "a.retired.", "a"}
    ets = build_event_types_v2(
        dm=dm, cm=cm, ca_uuid=CA_UUID, ca_identifier=CA_ID, observed_categories=observed
    )
    by_value = {et.value: et for et in ets}
    assert by_value["ca-1234_cm-1_a_live"].is_active is True
    for v in ("ca-1234_cm-1_a_retired", "ca-1234_cm-1_a"):
        assert by_value[v].is_active is False
    scope = choice_scope_key(ca_uuid=CA_UUID, cm=cm)
    field = derive_shared_choice_field(scope, "mineral")
    ref = by_value["ca-1234_cm-1_a_retired"].event_schema["json"]["properties"][
        "mineral"
    ]["anyOf"][0]["$ref"]
    assert ref.endswith(f"field={field}")
    sets = build_choice_sets(
        dm=dm, cm=cm, ca_uuid=CA_UUID, observed_categories=observed
    )
    assert field in {cs.field for cs in sets}


# ── POLYGON attributes: the event type's geometry ─────────────────


def _polygon_dm(*, polygon_active: bool = True, with_text: bool = True):
    attrs = [_cat_attr("boundary", is_active=polygon_active)]
    if with_text:
        attrs.append(_cat_attr("note"))
    return {
        "categories": [_category("clearing", display="Clearing", attributes=attrs)],
        "attributes": [_attr("boundary", "POLYGON"), _attr("note", "TEXT")],
    }


def test_geometry_type_is_left_out_of_the_payload_unless_set():
    et = ERV2EventType(value="v", display="V")
    assert "geometry_type" not in et.dict(by_alias=True, exclude_none=True)
    et.geometry_type = "Polygon"
    assert et.dict(by_alias=True, exclude_none=True)["geometry_type"] == "Polygon"


def test_a_category_with_a_polygon_attribute_is_a_polygon_event_type(caplog):
    with caplog.at_level("WARNING"):
        (et,) = build_event_types_v2(
            dm=_polygon_dm(), cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID
        )
    assert et.geometry_type == "Polygon"
    # the polygon is the event's geometry, not one of its fields
    assert list(et.event_schema["json"]["properties"]) == ["note"]
    assert list(et.event_schema["ui"]["fields"]) == ["note"]
    left = et.event_schema["ui"]["sections"]["section-1"]["leftColumn"]
    assert [f["name"] for f in left] == ["note"]
    assert not any("Unknown SMART type" in r.getMessage() for r in caplog.records)


def test_a_category_without_a_polygon_attribute_names_no_geometry_type():
    dm = {
        "categories": [_category("clearing", attributes=[_cat_attr("note")])],
        "attributes": [_attr("note", "TEXT")],
    }
    (et,) = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)
    assert et.geometry_type is None


def test_a_deprecated_polygon_attribute_does_not_make_the_type_a_polygon():
    (et,) = build_event_types_v2(
        dm=_polygon_dm(polygon_active=False),
        cm=None,
        ca_uuid=CA_UUID,
        ca_identifier=CA_ID,
    )
    assert et.geometry_type is None
    assert list(et.event_schema["json"]["properties"]) == ["note"]


def test_a_category_whose_only_attribute_is_a_polygon_is_still_built():
    (et,) = build_event_types_v2(
        dm=_polygon_dm(with_text=False), cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID
    )
    assert et.geometry_type == "Polygon" and et.is_active
    assert et.event_schema["json"]["properties"] == {}


def test_an_inherited_polygon_attribute_makes_the_leaf_a_polygon():
    dm = {
        "categories": [
            _category("land", attributes=[_cat_attr("boundary")]),
            _category("land.clearing", attributes=[_cat_attr("note")]),
        ],
        "attributes": [_attr("boundary", "POLYGON"), _attr("note", "TEXT")],
    }
    ets = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)
    leaf = next(e for e in ets if e.value.endswith("land_clearing"))
    assert leaf.geometry_type == "Polygon"
    assert list(leaf.event_schema["json"]["properties"]) == ["note"]


def test_a_leaf_that_disables_its_inherited_polygon_stays_a_point():
    dm = {
        "categories": [
            _category("land", attributes=[_cat_attr("boundary")]),
            _category(
                "land.clearing",
                attributes=[_cat_attr("boundary", is_active=False), _cat_attr("note")],
            ),
        ],
        "attributes": [_attr("boundary", "POLYGON"), _attr("note", "TEXT")],
    }
    ets = build_event_types_v2(dm=dm, cm=None, ca_uuid=CA_UUID, ca_identifier=CA_ID)
    leaf = next(e for e in ets if e.value.endswith("land_clearing"))
    assert leaf.geometry_type is None


def _polygon_variants(first: list, second: list) -> dict:
    return {
        "cm_uuid": "cm1",
        "categories": [
            {
                "path": "clearing.a",
                "hkeyPath": "land.clearing",
                "display": "Clearing A",
                "id": "n1",
                "attributes": [{"key": k} for k in first],
            },
            {
                "path": "clearing.b",
                "hkeyPath": "land.clearing",
                "display": "Clearing B",
                "id": "n2",
                "attributes": [{"key": k} for k in second],
            },
        ],
        "attributes": [],
    }


_POLYGON_VARIANT_DM = {
    "attributes": [
        {"key": "boundary", "type": "POLYGON", "display": "Boundary"},
        {"key": "note", "type": "TEXT", "display": "Note"},
    ]
}


def test_consolidated_variants_are_a_polygon_type_when_one_has_a_polygon():
    (et,) = build_event_types_v2(
        dm=_POLYGON_VARIANT_DM,
        cm=_polygon_variants(["boundary", "note"], ["note"]),
        ca_uuid="ca1",
        ca_identifier="CA",
        cm_variant_mode="consolidate",
    )
    assert et.geometry_type == "Polygon"
    assert not [k for k in et.event_schema["json"]["properties"] if "boundary" in k]


def test_consolidated_variants_with_only_a_polygon_are_still_built():
    """The polygon takes no field, so the schema holds the discriminator
    alone. The type still has to exist: its events carry the shape."""
    (et,) = build_event_types_v2(
        dm=_POLYGON_VARIANT_DM,
        cm=_polygon_variants(["boundary"], ["boundary"]),
        ca_uuid="ca1",
        ca_identifier="CA",
        cm_variant_mode="consolidate",
    )
    assert et.geometry_type == "Polygon"
    assert len(et.event_schema["json"]["properties"]) == 1
