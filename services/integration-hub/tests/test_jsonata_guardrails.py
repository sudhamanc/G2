"""jsonata-python guardrail verification (task 1.2, design D7/§3.6, TM-IH-08/17).

Proves the pinned ``jsonata-python`` (0.7.2) evaluation guardrails actually
preempt a runaway expression on the pinned Python 3.13:

- ``timeout`` (ms) raises ``D1012`` — the guardrail the hub configures with
  ``GALAXY_MAPPING_TIMEOUT_MS`` (default 2000, design §3.6);
- ``sequence`` raises ``D2015`` — the memory-exhaustion cap.

The hub's mapping engine (task 3.3) evaluates every request/response/
externalRef/status mapping with ``timeout=GALAXY_MAPPING_TIMEOUT_MS``,
``stack=500``, ``sequence=100000``; a trip fails the call as
``mapping-timeout`` (retryable) before any transformed payload is sent.
This test is the D7 open-item resolution: the package's ``timeout``
guardrail preempts a single long-running (tail-recursive infinite)
operation, so the fallback restricted-subset evaluator is not needed.
"""

from __future__ import annotations

import pytest
from jsonata import Jsonata
from jsonata.jexception import JException

#: The configured evaluation timeout in production (design §3.6:
#: ``GALAXY_MAPPING_TIMEOUT_MS``, default 2000). The test uses a shorter
#: bound so the suite stays fast — the guardrail mechanism is identical.
PRODUCTION_TIMEOUT_MS = 2000
TEST_TIMEOUT_MS = 250

#: A tail-recursive infinite loop — the exact shape the ``timeout``
#: guardrail exists for (``stack`` cannot catch it: the depth never grows).
RUNAWAY = "($f := function($n) { $f($n + 1) }; $f(1))"


def test_sanity_expression_evaluates() -> None:
    """The pinned package evaluates ordinary mapping-shaped expressions."""
    expr = Jsonata("$sum(Account.Order.Product.(Price * Quantity))")
    data = {"Account": {"Order": {"Product": [{"Price": 2, "Quantity": 3}]}}}
    assert expr.evaluate(data) == 6


def test_runaway_expression_raises_d1012_under_timeout() -> None:
    """A runaway expression raises D1012 under the configured timeout.

    TM-IH-08/TM-IH-17: without the guardrail an untrusted mapping
    expression could burn the Lambda forever; with it the evaluation is
    preempted and the hub fails the call as retryable ``mapping-timeout``
    before any payload is sent.
    """
    expr = Jsonata(RUNAWAY, timeout=TEST_TIMEOUT_MS)
    with pytest.raises(JException) as excinfo:
        expr.evaluate({})
    assert excinfo.value.get_error() == "D1012"


def test_runaway_expression_raises_d1012_under_production_timeout() -> None:
    """The guardrail trips under the production timeout value too (2000 ms).

    Same mechanism as the fast test — asserted once with the exact
    configured default so a package upgrade that changes the timeout
    semantics (e.g. only enforcing above some floor) is caught here.
    """
    expr = Jsonata(RUNAWAY, timeout=PRODUCTION_TIMEOUT_MS)
    with pytest.raises(JException) as excinfo:
        expr.evaluate({})
    assert excinfo.value.get_error() == "D1012"


def test_sequence_guardrail_raises_d2015() -> None:
    """The ``sequence`` cap (the hub configures 100000) raises D2015."""
    expr = Jsonata("[1..1000000]", sequence=1000)
    with pytest.raises(JException) as excinfo:
        expr.evaluate({})
    assert excinfo.value.get_error() == "D2015"
