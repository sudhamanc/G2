"""Matcher tests (task 3.2 — the eligibility rule; board m-1599 L4):
match/no-match, the payload-filter semantics (present + in-set matches;
absent path no match; value outside the set no match) and a disabled rule
never matching."""

from __future__ import annotations

from notifications import matcher


def _rule(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "enabled": True,
        "event_types": ["PlanJeopardyRaisedEvent"],
        "payload_filter": {},
    }
    base.update(overrides)
    return base


def test_event_name_extraction() -> None:
    assert (
        matcher.event_name_of("galaxy.orchestration.PlanJeopardyRaisedEvent")
        == "PlanJeopardyRaisedEvent"
    )


def test_matching_event_with_empty_filter() -> None:
    data = {"eventId": "ev-1", "event": {"planItem": {"id": "pi-1"}}}
    assert matcher.rule_matches(
        _rule(), "galaxy.orchestration.PlanJeopardyRaisedEvent", data
    )


def test_unlisted_event_type_does_not_match() -> None:
    data = {"eventId": "ev-1"}
    assert not matcher.rule_matches(
        _rule(), "galaxy.product-catalog.ProductSpecificationStateChangeEvent", data
    )


def test_disabled_rule_never_matches() -> None:
    data = {"eventId": "ev-1"}
    assert not matcher.rule_matches(
        _rule(enabled=False), "galaxy.orchestration.PlanJeopardyRaisedEvent", data
    )


def test_filter_present_and_in_set_matches() -> None:
    rule = _rule(
        event_types=["ProductOrderStateChangeEvent"],
        payload_filter={"event.productOrder.state": ["acknowledged"]},
    )
    data = {"event": {"productOrder": {"id": "po-2", "state": "acknowledged"}}}
    assert matcher.rule_matches(
        rule, "galaxy.product-ordering.ProductOrderStateChangeEvent", data
    )


def test_filter_value_outside_the_set_does_not_match() -> None:
    rule = _rule(
        event_types=["ProductOrderStateChangeEvent"],
        payload_filter={"event.productOrder.state": ["acknowledged"]},
    )
    data = {"event": {"productOrder": {"id": "po-1", "state": "inProgress"}}}
    assert not matcher.rule_matches(
        rule, "galaxy.product-ordering.ProductOrderStateChangeEvent", data
    )


def test_filter_absent_path_does_not_match() -> None:
    """L4 — the filter restricts, never widens: a path absent from the event
    data makes the rule not match."""
    rule = _rule(
        event_types=["ProductOrderStateChangeEvent"],
        payload_filter={"event.productOrder.state": ["acknowledged"]},
    )
    data = {"event": {"productOrder": {"id": "po-1"}}}  # no state
    assert not matcher.rule_matches(
        rule, "galaxy.product-ordering.ProductOrderStateChangeEvent", data
    )


def test_filter_string_value_form() -> None:
    """The allowed set may be a bare string (the contract's oneOf)."""
    rule = _rule(
        event_types=["ProductOrderStateChangeEvent"],
        payload_filter={"event.productOrder.state": "acknowledged"},
    )
    data = {"event": {"productOrder": {"state": "acknowledged"}}}
    assert matcher.rule_matches(
        rule, "galaxy.product-ordering.ProductOrderStateChangeEvent", data
    )


def test_filter_compares_as_strings() -> None:
    """Numbers/booleans compare as strings (the contract's match semantics)."""
    rule = _rule(payload_filter={"event.count": ["3"]})
    data = {"event": {"count": 3}}
    assert matcher.rule_matches(
        rule, "galaxy.orchestration.PlanJeopardyRaisedEvent", data
    )


def test_multiple_filter_paths_all_must_match() -> None:
    rule = _rule(
        event_types=["ProductOrderCreateEvent"],
        payload_filter={
            "event.productOrder.state": ["acknowledged"],
            "event.productOrder.channel": ["cpq"],
        },
    )
    both = {"event": {"productOrder": {"state": "acknowledged", "channel": "cpq"}}}
    one = {"event": {"productOrder": {"state": "acknowledged"}}}
    assert matcher.rule_matches(
        rule, "galaxy.product-ordering.ProductOrderCreateEvent", both
    )
    assert not matcher.rule_matches(
        rule, "galaxy.product-ordering.ProductOrderCreateEvent", one
    )


def test_payload_filter_matches_helper() -> None:
    assert matcher.payload_filter_matches({}, {"anything": 1})
    assert not matcher.payload_filter_matches({"a.b": ["x"]}, {"a": {"b": "y"}})
