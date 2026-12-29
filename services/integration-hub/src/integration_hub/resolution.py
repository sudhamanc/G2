"""Pure deterministic capability-routing resolution core (design §4.1).

``select_route`` is the in-Python matcher behind the hub resolution query: the
repository pre-filters route heads on typed columns (capability name and the
half-open effective window) and orders them by ``priority ASC``; this module
decides which of those effective rules matches the supplied order context.

Pure module — no I/O, no clock, no mutation of its inputs, no side effects.
No match returns ``None``, which the routing service maps to the capability's
generic manual adapter fallback.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

__all__ = ["select_route"]


def select_route(
    rules: Sequence[Mapping[str, Any]], context: Mapping[str, str]
) -> Mapping[str, Any] | None:
    """Return the first rule whose declared conditions all match, else None.

    ``rules`` arrive pre-ordered by ``priority ASC`` (the SQL ``ORDER BY
    priority``), so the first matching rule is the smallest-priority winner.
    Every declared condition must equal the corresponding context value
    exactly (case-sensitive string equality; conditions are ANDed). An absent
    context attribute never equals a declared value, so it matches only rules
    that do not declare it; an empty ``conditions`` object (``{}``) matches
    every context. No match returns ``None`` for the manual fallback.
    """
    for rule in rules:
        conditions: Mapping[str, Any] = rule["conditions"]
        if all(context.get(key) == value for key, value in conditions.items()):
            return rule
    return None
