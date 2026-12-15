"""Which event type an observation is written against when a site holds
several sets of event types for one conservation area: the base data model's
and one per configurable model.

SMART 8 records on a waypoint the configurable model that recorded it. The
rule, for one observation:

1. the waypoint names a model whose set has an event type for the category;
2. otherwise exactly one configurable model's set has one;
3. otherwise the base data model's set has one;
4. otherwise the observation has no route.

A category that several configurable models have is never given to one of
them by a guess: without the waypoint's word it goes to the base data model.

What is loaded is a choice apart from where it goes. A model can be skipped:
the observations of the waypoints that name it are left out, and are not
routed elsewhere. A set can skip categories: the observations the rule sends
to it for such a category are left out. Both are routes with the rule
LEFT_OUT and no event type.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

WAYPOINT_MODEL = "waypoint_model"
CATEGORY = "category"
BASE = "base"
RULES = (WAYPOINT_MODEL, CATEGORY, BASE)
LEFT_OUT = "left_out"  # chosen not to be loaded: a route with no event type


def norm_model(uuid: str | None) -> str | None:
    """A configurable model uuid as the routes compare it: lower-case, no
    hyphens. SMART, the bundle and a caller's options do not spell it alike."""
    return str(uuid).replace("-", "").lower() if uuid else None


@dataclass(frozen=True)
class EventTypeSet:
    """One set of event types on the site: those whose value starts with
    ``prefix``. ``model`` is the configurable model's uuid, or None for the
    base data model."""

    model: str | None
    prefix: str
    # category hkeys whose history is not loaded into this set
    skip_categories: frozenset = field(default_factory=frozenset)


@dataclass(frozen=True)
class Route:
    value: str | None  # the event type; None for LEFT_OUT
    set_index: int  # which of the sets it belongs to; -1 for a skipped model
    rule: str  # WAYPOINT_MODEL, CATEGORY, BASE or LEFT_OUT

    @property
    def left_out(self) -> bool:
        return self.rule == LEFT_OUT


def route(
    pairs: Iterable[tuple],
    sets: Sequence[EventTypeSet],
    per_set: Sequence[dict],
    skip_models: Iterable = (),
) -> dict:
    """The route of each (waypoint model, category hkey) pair.

    ``per_set`` holds, in the order of ``sets``, the event type each set has
    for a category ({hkey: value}). The result is keyed by the pair with its
    model normalised; a pair with no route is absent. A pair whose model is
    one of ``skip_models``, or whose destination is a category its set skips,
    has a LEFT_OUT route.
    """
    skipped = {norm_model(m) for m in skip_models}
    models = [norm_model(s.model) for s in sets]
    base = next((i for i, m in enumerate(models) if m is None), None)
    configurable = [i for i, m in enumerate(models) if m is not None]
    by_model = {models[i]: i for i in reversed(configurable)}
    out = {}
    for model, hkey in pairs:
        model = norm_model(model)
        if model is not None and model in skipped:
            out[(model, hkey)] = Route(None, -1, LEFT_OUT)
            continue
        own = by_model.get(model)
        having = [i for i in configurable if hkey in per_set[i]]
        if own is not None and hkey in per_set[own]:
            found = Route(per_set[own][hkey], own, WAYPOINT_MODEL)
        elif len(having) == 1:
            found = Route(per_set[having[0]][hkey], having[0], CATEGORY)
        elif base is not None and hkey in per_set[base]:
            found = Route(per_set[base][hkey], base, BASE)
        else:
            continue
        if hkey in sets[found.set_index].skip_categories:
            found = Route(None, found.set_index, LEFT_OUT)
        out[(model, hkey)] = found
    return out
