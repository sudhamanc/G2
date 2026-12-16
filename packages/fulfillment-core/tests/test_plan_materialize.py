"""Task 3.2 — the outcome plan and the single materialization function."""

from __future__ import annotations

from fulfillment_core.materialize import materialize
from fulfillment_core.plan import compute_plan
from fulfillment_core.profile import VendorProfile, WorkTypeDef

DEFINITION = WorkTypeDef(
    name="ott-security-activation",
    kind="activate",
    service_category="ott-security",
    status_progression=("pending", "received", "scheduled", "in-progress", "completed"),
    step_durations_ms=(0, 2000, 4000, 7000, 10000),
    description="test",
)

PROFILE = VendorProfile(
    system_id="cosmos",
    resource_name="workOrder",
    collection_key="workOrders",
    cancel_collection_key="workOrderCancellations",
    id_prefix="wo-",
    status_vocabulary=(
        "pending",
        "received",
        "scheduled",
        "in-progress",
        "completed",
        "failed",
        "cancelled",
    ),
    failure_error_code="FULFILLMENT_FAILED",
    work_types=(DEFINITION,),
)


def _plan(**overrides: object) -> object:
    kwargs: dict[str, object] = {
        "scenario": "happy-path",
        "seed": "demo-seed-1",
        "site_ref": "site-a",
        "work_id": "wo-test",
        "accepted_at_ms": 1_000_000,
        "callback_delay_ms": 500,
        "partial_failure_threshold": 0.5,
        "fail_after_offset_ms": 2000,
    }
    kwargs.update(overrides)
    return compute_plan(PROFILE, DEFINITION, **kwargs)  # type: ignore[arg-type]


def test_completed_plan_transitions_and_times() -> None:
    plan = _plan()
    assert [t["status"] for t in plan.transitions] == [  # type: ignore[attr-defined]
        "pending",
        "received",
        "scheduled",
        "in-progress",
        "completed",
    ]
    assert [t["plannedAtMs"] for t in plan.transitions] == [  # type: ignore[attr-defined]
        1_000_000,
        1_002_000,
        1_004_000,
        1_007_000,
        1_010_000,
    ]
    assert plan.final_outcome == "completed"  # type: ignore[attr-defined]
    assert plan.terminal_at_ms == 1_010_000  # type: ignore[attr-defined]
    assert plan.callback_due_at_ms == 1_010_500  # type: ignore[attr-defined]
    assert plan.outcome_error is None  # type: ignore[attr-defined]


def test_failed_plan_fails_at_last_intermediate_plus_offset() -> None:
    plan = _plan(scenario="rejection-after-accept")
    assert plan.final_outcome == "failed"  # type: ignore[attr-defined]
    statuses = [t["status"] for t in plan.transitions]  # type: ignore[attr-defined]
    assert statuses[-2:] == ["in-progress", "failed"]
    last_intermediate_at = plan.transitions[-2]["plannedAtMs"]  # type: ignore[attr-defined]
    assert plan.terminal_at_ms == last_intermediate_at + 2000  # type: ignore[attr-defined]
    error = plan.outcome_error  # type: ignore[attr-defined]
    assert error is not None and error["code"] == "FULFILLMENT_FAILED"  # type: ignore[attr-defined]


def test_callback_due_never_before_terminal() -> None:
    for scenario in (
        "happy-path",
        "partial-failure",
        "timeout",
        "late-callback",
        "rejection-after-accept",
        "fail-first-succeeds-on-retry",
    ):
        for delay in (0, 500, 7_200_000):
            plan = _plan(scenario=scenario, callback_delay_ms=delay)
            assert plan.callback_due_at_ms >= plan.terminal_at_ms  # type: ignore[attr-defined]


def test_partial_failure_is_site_keyed_not_arrival_ordered() -> None:
    # The pinned demo mix (seed demo-seed-1, threshold 0.5): site-a and
    # site-b complete, site-c fails — independent of arrival order.
    outcomes = {
        site: _plan(scenario="partial-failure", site_ref=site).final_outcome  # type: ignore[attr-defined]
        for site in ("site-c", "site-a", "site-b")  # deliberately out of order
    }
    assert outcomes == {
        "site-a": "completed",
        "site-b": "completed",
        "site-c": "failed",
    }


# -- materialization properties ---------------------------------------------------


def _work(**overrides: object) -> dict[str, object]:
    plan = _plan()
    work: dict[str, object] = {
        "cancelledAt": None,
        "outcomePlan": {
            "transitions": [dict(t) for t in plan.transitions],  # type: ignore[attr-defined]
            "finalOutcome": plan.final_outcome,  # type: ignore[attr-defined]
            "outcomeError": plan.outcome_error,  # type: ignore[attr-defined]
            "terminalAtMs": plan.terminal_at_ms,  # type: ignore[attr-defined]
            "callbackDueAtMs": plan.callback_due_at_ms,  # type: ignore[attr-defined]
        },
    }
    work.update(overrides)
    return work


def test_materialization_follows_the_ordered_progression() -> None:
    work = _work()
    assert materialize(work, 999_999) == "pending"
    assert materialize(work, 1_001_999) == "pending"
    assert materialize(work, 1_002_000) == "received"
    assert materialize(work, 1_005_000) == "scheduled"
    assert materialize(work, 1_009_999) == "in-progress"
    assert materialize(work, 1_010_000) == "completed"  # terminal at terminalAtMs
    assert materialize(work, 9_999_999_999) == "completed"  # remains retrievable


def test_materialization_never_skips_a_state() -> None:
    work = _work()
    seen = [materialize(work, t) for t in range(999_000, 1_011_000, 1000)]
    order = ["pending", "received", "scheduled", "in-progress", "completed"]
    indexes = [order.index(s) for s in seen]
    assert indexes == sorted(indexes)  # monotonic — no state skipped


def test_cancellation_wins_any_time_pre_terminal() -> None:
    work = _work(cancelledAt=1_003_000)
    assert materialize(work, 1_003_500) == "cancelled"
    assert materialize(work, 99_999_999) == "cancelled"


def test_failed_terminal_at_terminal_at_ms() -> None:
    plan = _plan(scenario="rejection-after-accept")
    work = {
        "cancelledAt": None,
        "outcomePlan": {
            "transitions": [dict(t) for t in plan.transitions],  # type: ignore[attr-defined]
            "finalOutcome": plan.final_outcome,  # type: ignore[attr-defined]
            "outcomeError": plan.outcome_error,  # type: ignore[attr-defined]
            "terminalAtMs": plan.terminal_at_ms,  # type: ignore[attr-defined]
            "callbackDueAtMs": plan.callback_due_at_ms,  # type: ignore[attr-defined]
        },
    }
    assert materialize(work, int(plan.terminal_at_ms) - 1) == "in-progress"  # type: ignore[attr-defined]
    assert materialize(work, int(plan.terminal_at_ms)) == "failed"  # type: ignore[attr-defined]
