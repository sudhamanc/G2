"""The eligibility rule — when an event is actionable for a rule (design ›
Workflows 1 step 4; board m-1599 L4).

A rule is actionable for an event only when **all** of:

1. the rule is ``enabled``;
2. the event's TMF name (the last segment of the CloudEvents ``type``) is in
   the rule's ``event_types``;
3. **every** ``payload_filter`` dot-path is present in the event's ``data``
   with its value in the allowed set.

Filter semantics (L4 — the filter **restricts**, never widens): a path
absent from the event data makes the rule not match; a value outside the
allowed set makes it not match. Values are compared as strings (numbers and
booleans included — ``str(value)``). An empty filter (the default) matches
every event of the rule's types.

Enabled rules load whole per batch (D8 — no cache; a rule edit affects the
next event with no deploy).
"""

from __future__ import annotations

from typing import Any

__all__ = ["event_name_of", "payload_filter_matches", "rule_matches"]


def event_name_of(cloudevents_type: str) -> str:
    """The TMF event name — the last segment of ``galaxy.<component>.<Name>``
    (e.g. ``PlanJeopardyRaisedEvent``)."""
    return cloudevents_type.rsplit(".", 1)[-1]


def _resolve_dot_path(data: dict[str, Any], path: str) -> tuple[bool, Any]:
    """Walk a dot-path through ``data``; return ``(present, value)``."""
    current: Any = data
    for segment in path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def payload_filter_matches(
    payload_filter: dict[str, Any], data: dict[str, Any]
) -> bool:
    """Every configured path present in ``data`` with its value in the
    allowed set (L4). An empty filter matches everything."""
    for path, allowed in payload_filter.items():
        present, value = _resolve_dot_path(data, path)
        if not present:
            return False
        allowed_values = allowed if isinstance(allowed, list) else [allowed]
        as_string = str(value)
        if not any(str(candidate) == as_string for candidate in allowed_values):
            return False
    return True


def rule_matches(
    rule: dict[str, Any], cloudevents_type: str, data: dict[str, Any]
) -> bool:
    """The full eligibility rule for one event against one enabled rule."""
    if not rule.get("enabled", False):
        return False
    event_types = rule.get("event_types") or []
    event_name = event_name_of(cloudevents_type)
    if event_name not in event_types:
        return False
    return payload_filter_matches(rule.get("payload_filter") or {}, data)
