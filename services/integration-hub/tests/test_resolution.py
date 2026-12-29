"""Pure capability-routing resolution core tests (task 1.6, design §4.1).

Spec scenarios pinned here: ``Capability routing resolution is deterministic
and context-based`` (smallest-priority rule wins, AND exact condition match,
zero-condition default rule, identical result on repetition) and ``Every
capability has a generic manual adapter fallback`` (no matching rule yields
``None`` -> manual fallback). Rules arrive pre-ordered by ``priority ASC``
(the SQL ``ORDER BY priority``); the matcher returns the first matching rule
and is pure: no I/O, no clock and no mutation of its inputs.
"""

from __future__ import annotations

import time
from types import MappingProxyType
from typing import Any

import pytest

from integration_hub.resolution import select_route


def _rule(rule_id: str, priority: int, conditions: dict[str, str]) -> dict[str, Any]:
    """A route row shaped like the §4.1 SQL projection."""
    return {
        "id": rule_id,
        "priority": priority,
        "conditions": conditions,
        "adapter_id": f"ca-{rule_id}",
    }


def test_resolution__deterministic_and_context_based__smallest_priority_wins() -> None:
    """Spec: with an effective priority 20 rule and a priority 5 rule matching
    the context, the priority 5 rule is selected (rules ordered priority ASC)."""
    shared = _rule("route-20", 20, {"region": "US"})
    acme = _rule("route-5", 5, {"region": "US", "vendor": "ACME"})
    rules = [acme, shared]
    context = {"region": "US", "vendor": "ACME"}

    selected = select_route(rules, context)

    assert selected is acme
    assert selected["id"] == "route-5"
    assert selected["adapter_id"] == "ca-route-5"


def test_resolution__deterministic_and_context_based__skips_non_matching_lower_priority() -> (
    None
):
    """Spec: a rule with mismatching condition does not match; the next
    matching rule in priority order wins."""
    acme = _rule("route-5", 5, {"vendor": "ACME"})
    default = _rule("route-100", 100, {})
    rules = [acme, default]
    context = {"vendor": "BETA"}

    selected = select_route(rules, context)

    assert selected is default
    assert selected["priority"] == 100


def test_resolution__deterministic_and_context_based__multiple_matching_rules_first_in_order_wins() -> (
    None
):
    """Two matching rules: the first (smallest priority) is returned."""
    first = _rule("route-10", 10, {"vendor": "ACME"})
    second = _rule("route-20", 20, {"vendor": "ACME"})
    rules = [first, second]

    selected = select_route(rules, {"vendor": "ACME"})

    assert selected is first


def test_resolution__deterministic_and_context_based__exact_case_sensitive_match() -> (
    None
):
    """Spec: every declared condition equals the corresponding context value
    exactly and case-sensitively (``vendor=acme`` != ``ACME``)."""
    rule = _rule("route-5", 5, {"vendor": "ACME", "region": "US"})
    rules = [rule]

    assert select_route(rules, {"vendor": "ACME", "region": "US"}) is rule
    # Case differences never match.
    assert select_route(rules, {"vendor": "acme", "region": "US"}) is None
    assert select_route(rules, {"vendor": "ACME", "region": "us"}) is None
    assert select_route(rules, {"vendor": "ACMe", "region": "US"}) is None


def test_resolution__deterministic_and_context_based__conditions_are_anded() -> None:
    """Every declared condition must match (AND); a partial context or a
    mismatching attribute yields no match, extra context attributes are
    allowed."""
    rule = _rule("route-5", 5, {"vendor": "ACME", "region": "US"})
    rules = [rule]

    assert select_route(rules, {"vendor": "ACME"}) is None
    assert select_route(rules, {"vendor": "ACME", "region": "EU"}) is None
    assert (
        select_route(
            rules,
            {"vendor": "ACME", "region": "US", "customerId": "cust-9"},
        )
        is rule
    )


def test_resolution__deterministic_and_context_based__absent_attribute_never_matches_declared_value() -> (
    None
):
    """An absent context attribute matches only rules not declaring it."""
    rule = _rule("route-5", 5, {"vendor": "ACME"})
    rules = [rule]

    assert select_route(rules, {}) is None
    assert select_route(rules, {"region": "US"}) is None
    assert select_route(rules, {"region": "US", "customerId": "cust-9"}) is None


def test_resolution__deterministic_and_context_based__empty_conditions_rule_matches_all_contexts() -> (
    None
):
    """Spec: a zero-condition rule (``{}``) is a default rule matching every
    context."""
    default = _rule("route-100", 100, {})
    rules = [default]

    assert select_route(rules, {}) is default
    assert select_route(rules, {"vendor": "BETA"}) is default
    assert select_route(rules, {"vendor": "ACME", "region": "US"}) is default
    assert (
        select_route(
            rules,
            {
                "vendor": "ACME",
                "productSpecificationId": "ps-1",
                "region": "US",
                "customerId": "cust-9",
            },
        )
        is default
    )


def test_resolution__manual_fallback__no_matching_rule_returns_none() -> None:
    """Spec: no matching rule resolves to the generic manual adapter -> the
    pure matcher returns ``None``."""
    assert select_route([], {"vendor": "GAMMA"}) is None

    rules = [
        _rule("route-5", 5, {"vendor": "ACME"}),
        _rule("route-10", 10, {"region": "US"}),
    ]
    assert select_route(rules, {"vendor": "GAMMA"}) is None
    assert select_route(rules, {"vendor": "GAMMA", "region": "EU"}) is None


def test_resolution__deterministic_and_context_based__repeated_inputs_yield_identical_result() -> (
    None
):
    """Spec: the same rules and context always yield the same result."""
    acme = _rule("route-5", 5, {"vendor": "ACME", "region": "US"})
    shared = _rule("route-20", 20, {"region": "US"})
    rules = [acme, shared]
    context = {"vendor": "ACME", "region": "US"}

    first = select_route(rules, context)
    second = select_route(rules, context)

    assert first is acme
    assert second is acme
    assert first is second
    assert first["id"] == second["id"] == "route-5"
    # Context key insertion order does not change the outcome.
    assert select_route(rules, {"region": "US", "vendor": "ACME"}) is acme


def test_resolution__pure_core__no_io_clock_or_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The matcher performs no I/O, reads no clock and mutates neither rules
    nor context (proved with immutable mappings and a poisoned clock)."""
    conditions = MappingProxyType({"vendor": "ACME"})
    rules: tuple[MappingProxyType[str, Any], ...] = (
        MappingProxyType({"id": "route-5", "priority": 5, "conditions": conditions}),
    )
    context = MappingProxyType({"vendor": "ACME"})

    def _no_clock() -> None:
        raise AssertionError("select_route must not read the clock")

    monkeypatch.setattr(time, "time", _no_clock)
    monkeypatch.setattr(time, "monotonic", _no_clock)

    selected = select_route(rules, context)

    assert selected is rules[0]


def test_resolution__pure_core__does_not_mutate_inputs() -> None:
    """Calling the matcher leaves the rule and context mappings unchanged."""
    rule = _rule("route-5", 5, {"vendor": "ACME"})
    rules = [rule]
    context = {"vendor": "ACME"}
    rules_before = [dict(rule, conditions=dict(rule["conditions"]))]
    context_before = dict(context)

    selected = select_route(rules, context)

    assert selected is rule
    assert rules == rules_before
    assert context == context_before
