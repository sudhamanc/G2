"""Mapping engine evaluation-core tests (task 3.3, design §3.6; TM-IH-08/17).

Compile rejection at save, a deliberately slow expression tripping the
timeout guardrail with **no partial payload**, and the data-only property.
"""

from __future__ import annotations

import pytest

from integration_hub.mappings import (
    InvalidMappingExpressionError,
    MappingEvaluationError,
    MappingTimeoutError,
    compile_expression,
    evaluate_expression,
    evaluate_optional,
)

#: A tail-recursive infinite loop — the guardrail shape (test 1.2).
RUNAWAY = "($f := function($n) { $f($n + 1) }; $f(1))"

FAST_TIMEOUT_MS = 250


def test_compile_accepts_a_valid_expression() -> None:
    compile_expression('{"serviceType": productType}')


def test_compile_rejects_an_invalid_expression() -> None:
    """Save time: an expression that cannot be parsed/compiled raises — the
    caller stores nothing and the previous active version stays active."""
    with pytest.raises(InvalidMappingExpressionError):
        compile_expression('{"unclosed": ')
    with pytest.raises(InvalidMappingExpressionError):
        compile_expression("$unknownFunction(")


def test_compile_rejects_raw_parser_errors_as_invalid_expression() -> None:
    """IH-02: the jsonata parser raises raw non-JException errors (KeyError)
    for some malformed inputs; those are InvalidMappingExpression (400), never
    a 500. A user-supplied expression must never produce a 500."""
    for expression in ["!", "~~~"]:
        with pytest.raises(InvalidMappingExpressionError):
            compile_expression(expression)
        # The guarded evaluation path maps it the same way (400, not 500).
        with pytest.raises(InvalidMappingExpressionError):
            evaluate_expression(expression, {"a": 1}, timeout_ms=2000)


def test_slow_expression_trips_the_timeout_with_no_partial_payload() -> None:
    """A guardrail trip fails the evaluation before any payload exists —
    the mapped payload is built in memory and only sent after successful
    evaluation (design §3.6)."""
    with pytest.raises(MappingTimeoutError):
        evaluate_expression(RUNAWAY, {}, timeout_ms=FAST_TIMEOUT_MS)


def test_valid_expression_failing_data_raises_mapping_error() -> None:
    """A valid expression against data that breaks it → mapping-error
    (retryable, bounded by the caller's retry policy)."""
    with pytest.raises(MappingEvaluationError):
        evaluate_expression("1 + {}", {}, timeout_ms=1000)  # T2002 type error


def test_evaluation_returns_the_full_mapped_payload() -> None:
    result = evaluate_expression(
        '{"serviceType": productType, "site": siteId}',
        {"productType": "dia", "siteId": "site-1", "extra": "dropped"},
        timeout_ms=1000,
    )
    assert result == {"serviceType": "dia", "site": "site-1"}


def test_evaluate_optional_passes_through_without_an_expression() -> None:
    payload = {"a": 1}
    assert evaluate_optional(None, payload, timeout_ms=1000) is payload
    assert evaluate_optional("", payload, timeout_ms=1000) is payload


def test_evaluate_optional_evaluates_when_present() -> None:
    assert (
        evaluate_optional("$sum(values)", {"values": [1, 2, 3]}, timeout_ms=1000) == 6
    )


def test_guardrails_are_configured_on_every_evaluation() -> None:
    """The stack/sequence caps are part of the evaluation contract: a
    sequence longer than the cap trips D2015 → mapping-timeout."""
    with pytest.raises(MappingTimeoutError):
        # The sequence cap is 100000; this expression builds 100001 items.
        evaluate_expression("[1..100001]", {}, timeout_ms=5000)
