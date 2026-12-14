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
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

WAYPOINT_MODEL = "waypoint_model"
CATEGORY = "category"
BASE = "base"
RULES = (WAYPOINT_MODEL, CATEGORY, BASE)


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


@dataclass(frozen=True)
class Route:
    value: str  # the event type
    set_index: int  # which of the sets it belongs to
    rule: str  # WAYPOINT_MODEL, CATEGORY or BASE


def route(
    pairs: Iterable[tuple], sets: Sequence[EventTypeSet], per_set: Sequence[dict]
) -> dict:
    """The route of each (waypoint model, category hkey) pair.

    ``per_set`` holds, in the order of ``sets``, the event type each set has
    for a category ({hkey: value}). The result is keyed by the pair with its
    model normalised; a pair with no route is absent.
    """
    models = [norm_model(s.model) for s in sets]
    base = next((i for i, m in enumerate(models) if m is None), None)
    configurable = [i for i, m in enumerate(models) if m is not None]
    by_model = {models[i]: i for i in reversed(configurable)}
    out = {}
    for model, hkey in pairs:
        model = norm_model(model)
        own = by_model.get(model)
        if own is not None and hkey in per_set[own]:
            out[(model, hkey)] = Route(per_set[own][hkey], own, WAYPOINT_MODEL)
            continue
        having = [i for i in configurable if hkey in per_set[i]]
        if len(having) == 1:
            out[(model, hkey)] = Route(per_set[having[0]][hkey], having[0], CATEGORY)
        elif base is not None and hkey in per_set[base]:
            out[(model, hkey)] = Route(per_set[base][hkey], base, BASE)
    return out
