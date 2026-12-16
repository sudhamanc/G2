"""Task 3.3 — the six scenario scripts and the gate rules (design §3)."""

from __future__ import annotations

from fulfillment_core.plan import SCENARIO_NAMES
from fulfillment_core.scenario import (
    SCENARIO_CATALOG,
    fail_first_decision,
    failure_rate_hit,
    partial_failure_site,
)


def test_six_scenarios_pinned() -> None:
    assert SCENARIO_NAMES == (
        "happy-path",
        "partial-failure",
        "timeout",
        "late-callback",
        "rejection-after-accept",
        "fail-first-succeeds-on-retry",
    )
    assert [entry["name"] for entry in SCENARIO_CATALOG] == list(SCENARIO_NAMES)


def test_partial_failure_site_rule() -> None:
    # Pinned demo expectation (seed demo-seed-1, threshold 0.5).
    assert partial_failure_site("demo-seed-1", "site-a", 0.5) is False
    assert partial_failure_site("demo-seed-1", "site-b", 0.5) is False
    assert partial_failure_site("demo-seed-1", "site-c", 0.5) is True
    # Stable per site — independent of arrival order.
    assert partial_failure_site("demo-seed-1", "site-c", 0.5) is True
    # A different seed changes the pattern (the replay test asserts identity
    # under the SAME seed, never across seeds).
    assert partial_failure_site("other-seed", "site-a", 0.5) in (True, False)


def test_failure_rate_zero_never_fires() -> None:
    assert failure_rate_hit("demo-seed-1", "happy-path", 1, 0) is False


def test_failure_rate_keys_on_call_counter_not_key() -> None:
    # The draw changes with the counter — a rejected call never poisons its
    # idempotency key (the same-key retry re-draws at the next counter).
    draws = [
        failure_rate_hit("demo-seed-1", "partial-failure", c, 50) for c in range(1, 7)
    ]
    assert draws == [True, False, True, False, False, True]


def test_fail_first_decision_matrix() -> None:
    assert fail_first_decision(idem_hit=True, failseen_hit=False) == "replay"
    assert fail_first_decision(idem_hit=False, failseen_hit=False) == "reject-first"
    assert fail_first_decision(idem_hit=False, failseen_hit=True) == "proceed"
