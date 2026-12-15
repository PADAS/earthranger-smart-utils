from __future__ import annotations

from er_smart_sync.event_type_routes import EventTypeSet, Route, norm_model, route

SETS = [
    EventTypeSet(None, "base"),
    EventTypeSet("aa11", "herders"),
    EventTypeSet("bb22", "research"),
]
PER_SET = [
    {"water.": "base_water", "fire.": "base_fire"},
    {"water.": "herders_water", "boma.": "herders_boma"},
    {"water.": "research_water", "den.": "research_den"},
]


def test_the_waypoints_model_wins():
    routes = route([("aa11", "water.")], SETS, PER_SET)
    assert routes[("aa11", "water.")] == Route("herders_water", 1, "waypoint_model")


def test_a_model_uuid_matches_whatever_its_spelling():
    assert norm_model("AA-11") == "aa11"
    assert norm_model("") is None and norm_model(None) is None
    routes = route([("AA-11", "water.")], SETS, PER_SET)
    assert routes[("aa11", "water.")].value == "herders_water"
    spelled = [SETS[0], EventTypeSet("Aa-11", "herders"), SETS[2]]
    assert route([("aa11", "water.")], spelled, PER_SET)[("aa11", "water.")].rule == (
        "waypoint_model"
    )


def test_an_unmarked_observation_goes_to_the_one_model_that_has_the_category():
    routes = route([(None, "boma.")], SETS, PER_SET)
    assert routes[(None, "boma.")] == Route("herders_boma", 1, "category")


def test_a_category_on_two_loaded_models_goes_to_the_base_model():
    routes = route([(None, "water.")], SETS, PER_SET)
    assert routes[(None, "water.")] == Route("base_water", 0, "base")


def test_a_model_that_is_not_loaded_counts_as_no_model():
    routes = route([("cc33", "boma.")], SETS, PER_SET)
    assert routes[("cc33", "boma.")] == Route("herders_boma", 1, "category")


def test_a_marked_model_without_the_category_falls_through():
    routes = route([("aa11", "den."), ("aa11", "fire.")], SETS, PER_SET)
    assert routes[("aa11", "den.")] == Route("research_den", 2, "category")
    assert routes[("aa11", "fire.")] == Route("base_fire", 0, "base")


def test_no_route_without_a_base_model():
    assert route([(None, "water.")], SETS[1:], PER_SET[1:]) == {}


def test_nothing_has_a_category_no_set_has():
    assert route([(None, "ghost.")], SETS, PER_SET) == {}


def test_a_skipped_model_is_left_out_not_routed_elsewhere():
    routes = route(
        [("cc33", "boma."), ("cc33", "water."), (None, "boma.")],
        SETS,
        PER_SET,
        skip_models=["CC-33"],
    )
    assert routes[("cc33", "boma.")] == Route(None, -1, "left_out")
    assert routes[("cc33", "water.")] == Route(None, -1, "left_out")
    assert routes[(None, "boma.")].rule == "category"


def test_a_skipped_category_leaves_out_what_was_bound_for_it():
    sets = [
        SETS[0],
        EventTypeSet("aa11", "herders", frozenset({"boma."})),
        SETS[2],
    ]
    routes = route(
        [("aa11", "boma."), (None, "boma."), ("aa11", "water."), ("bb22", "den.")],
        sets,
        PER_SET,
    )
    assert routes[("aa11", "boma.")] == Route(None, 1, "left_out")
    assert routes[(None, "boma.")] == Route(None, 1, "left_out")
    assert routes[("aa11", "water.")].value == "herders_water"
    assert routes[("bb22", "den.")].value == "research_den"


def test_a_skipped_category_of_the_base_model():
    sets = [EventTypeSet(None, "base", frozenset({"water."})), *SETS[1:]]
    routes = route([(None, "water."), ("aa11", "water.")], sets, PER_SET)
    assert routes[(None, "water.")] == Route(None, 0, "left_out")
    assert routes[("aa11", "water.")].value == "herders_water"
