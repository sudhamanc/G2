"""Domain-logic tests (tasks 3.1-3.3) — pure functions, no I/O.

Task 3.1: every allowed and every rejected item/plan transition, the
ready-item rules (hold freeze, skip eligibility, cancelling), each
signal-mapping row, and the ancestor-PONR propagation incl. monotonicity.

Task 3.2: the full command × phase × PONR × terminal matrix (every accept
window and every reject condition, incl. cancel/amend landing after the
item crossed PONR — the saga never runs).

Task 3.3: the six diff/cancellation scenarios — "Revision adds a site",
"Pre-PONR change amends in place", "Post-PONR change is realized or
rejected", "Cancellation before any item starts", "Cancellation mid-flight",
"Post-PONR cancellation is reported, not silently dropped" — plus the diff
shape, the generation-increment rule and the revision dedupe guard.
"""

from __future__ import annotations

import itertools

import pytest

from orchestration.domain import (
    CANCEL_REASON_ALREADY_CANCELLED,
    CANCEL_REASON_DIFFERENT_IN_FLIGHT,
    CANCEL_REASON_PLAN_NOT_ACTIVE,
    DEPENDENCY_SATISFIED_STATES,
    DIFF_ACTION_AMEND,
    DIFF_ACTION_CANCEL,
    DIFF_ACTION_EXPAND_AND_ADD,
    DIFF_ACTION_FOLLOW_ON_OR_REJECT,
    ITEM_IN_FLIGHT_STATES,
    ITEM_STATES,
    ITEM_TERMINAL_STATES,
    ITEM_TRANSITIONS,
    PLAN_STATES,
    PLAN_TRANSITIONS,
    REASON_AT_PONR,
    REASON_PAST_PONR,
    REASON_PHASE_NOT_ELIGIBLE,
    REASON_TERMINAL,
    REASON_UNKNOWN_COMMAND,
    REPORT_SIGNALS,
    SIGNAL_ASSESSMENT_COMPLETE,
    SIGNAL_CANCELLATION_CONFIRMED,
    SIGNAL_FIRST_ACTIVITY,
    SIGNAL_WORK_COMPLETE,
    SIGNAL_WORK_FAILED,
    SIGNAL_WORK_MUST_STOP,
    SIGNAL_WORK_PARTIAL,
    WAIT_FOR_COMPLETION,
    WAIT_FOR_OPERATOR,
    CancellationPlan,
    ControlDecision,
    DiffEntry,
    ItemView,
    PlanView,
    RevisionDiff,
    ServiceOrderItemView,
    build_amendment_rejection_report,
    can_transition_item,
    can_transition_plan,
    cancellation_finalizable,
    compute_order_status_counts,
    compute_past_ponr,
    compute_plan_jeopardy,
    compute_plan_rollup,
    compute_ponr_position,
    compute_ready_items,
    diff_revision,
    map_report_signals,
    next_revision_generation,
    plan_cancellation,
    revision_already_applied,
    signal_assessment_complete,
    signal_cancellation_confirmed,
    signal_first_activity,
    signal_work_complete,
    signal_work_failed,
    signal_work_must_stop,
    signal_work_partial,
    validate_control,
)


def item(item_id: str, state: str = "pending", **kwargs: object) -> ItemView:
    return ItemView(id=item_id, state=state, **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# Item state machine — every allowed transition
# --------------------------------------------------------------------------

ALLOWED_ITEM_TRANSITIONS = [
    ("pending", "running"),  # coordinator start (D3)
    ("pending", "cancelled"),  # cancellation before any item starts
    ("running", "waiting"),  # entered wait-for-completion
    ("running", "completed"),  # sync completion mode
    ("running", "fallout"),  # retries exhausted / non-retryable failure
    ("running", "compensating"),  # cancel/compensate pre-PONR (saga)
    ("running", "cancelled"),  # cancel pre-PONR, no compensations
    ("running", "rolled_over"),  # rollover guard fired
    ("waiting", "completed"),  # callback/poll success
    ("waiting", "fallout"),  # polling exhausted / step timeout
    ("waiting", "compensating"),  # cancel/compensate pre-PONR
    ("waiting", "cancelled"),  # cancel pre-PONR, no compensations
    ("waiting", "skipped"),  # skip pre-PONR
    ("fallout", "running"),  # operator retry (new attempt)
    ("fallout", "skipped"),  # operator skip — dependents become eligible
    ("fallout", "compensating"),  # operator compensate pre-PONR
    ("fallout", "cancelled"),  # operator cancel pre-PONR
    ("fallout", "failed"),  # failure finalized (interpretation note)
    ("compensating", "compensated"),  # saga ended
    ("compensating", "cancelled"),  # saga ended
    ("rolled_over", "running"),  # g+1 continuation
]


@pytest.mark.parametrize(("current", "target"), ALLOWED_ITEM_TRANSITIONS)
def test_item_allowed_transitions(current: str, target: str) -> None:
    assert can_transition_item(current, target) is True


@pytest.mark.parametrize("current", sorted(ITEM_TERMINAL_STATES))
def test_item_terminal_states_allow_nothing(current: str) -> None:
    for target in ITEM_STATES:
        assert can_transition_item(current, target) is False


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "waiting"),
        ("pending", "completed"),
        ("pending", "fallout"),
        ("pending", "skipped"),
        ("running", "pending"),
        ("running", "skipped"),
        ("running", "running"),
        ("waiting", "running"),
        ("waiting", "pending"),
        ("waiting", "waiting"),
        ("fallout", "pending"),
        ("fallout", "completed"),
        ("fallout", "waiting"),
        ("compensating", "running"),
        ("compensating", "completed"),
        ("compensating", "skipped"),
        ("rolled_over", "completed"),
        ("rolled_over", "fallout"),
        ("rolled_over", "cancelled"),
        ("completed", "running"),
        ("failed", "running"),
        ("skipped", "running"),
        ("compensated", "cancelled"),
        ("cancelled", "running"),
    ],
)
def test_item_rejected_transitions(current: str, target: str) -> None:
    assert can_transition_item(current, target) is False


def test_item_transition_map_covers_exactly_the_enum() -> None:
    assert set(ITEM_TRANSITIONS) == ITEM_STATES
    for targets in ITEM_TRANSITIONS.values():
        assert targets <= ITEM_STATES


def test_item_transition_matrix_full() -> None:
    """The full 11×11 matrix: allowed iff the pinned edge exists."""
    for current, target in itertools.product(sorted(ITEM_STATES), repeat=2):
        expected = target in ITEM_TRANSITIONS[current]
        assert can_transition_item(current, target) is expected


def test_item_unknown_state_allows_nothing() -> None:
    assert can_transition_item("exploded", "running") is False
    assert can_transition_item("pending", "exploded") is False


# --------------------------------------------------------------------------
# Plan state machine — every allowed and every rejected transition
# --------------------------------------------------------------------------

ALLOWED_PLAN_TRANSITIONS = [
    ("active", "hold"),
    ("hold", "active"),
    ("active", "completed"),
    ("active", "partial"),
    ("active", "failed"),
    ("active", "cancelling"),
    ("cancelling", "cancelled"),
]


@pytest.mark.parametrize(("current", "target"), ALLOWED_PLAN_TRANSITIONS)
def test_plan_allowed_transitions(current: str, target: str) -> None:
    assert can_transition_plan(current, target) is True


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("active", "cancelled"),  # only via cancelling
        ("active", "active"),
        ("hold", "completed"),
        ("hold", "cancelling"),  # pinned: cancelling starts from active only
        ("hold", "cancelled"),
        ("cancelling", "completed"),
        ("cancelling", "active"),
        ("cancelling", "hold"),
        ("completed", "active"),
        ("partial", "active"),
        ("failed", "active"),
        ("cancelled", "active"),
        ("cancelled", "cancelling"),
    ],
)
def test_plan_rejected_transitions(current: str, target: str) -> None:
    assert can_transition_plan(current, target) is False


def test_plan_transition_matrix_full() -> None:
    for current, target in itertools.product(sorted(PLAN_STATES), repeat=2):
        expected = target in PLAN_TRANSITIONS[current]
        assert can_transition_plan(current, target) is expected


# --------------------------------------------------------------------------
# Ready-item computation
# --------------------------------------------------------------------------


def test_ready_item_without_dependencies() -> None:
    items = [item("a"), item("b")]
    assert compute_ready_items(plan_state="active", items=items) == ["a", "b"]


def test_ready_item_requires_all_dependencies_completed() -> None:
    items = [
        item("a", "completed"),
        item("b", "running"),
        item("c", depends_on=("a", "b")),
    ]
    assert compute_ready_items(plan_state="active", items=items) == []


def test_skip_makes_dependents_eligible() -> None:
    items = [
        item("a", "skipped"),
        item("b", depends_on=("a",)),
    ]
    assert compute_ready_items(plan_state="active", items=items) == ["b"]


def test_mixed_completed_and_skipped_dependencies() -> None:
    items = [
        item("a", "completed"),
        item("b", "skipped"),
        item("c", depends_on=("a", "b")),
        item("d", depends_on=("a",), state="pending"),
    ]
    assert compute_ready_items(plan_state="active", items=items) == ["c", "d"]


def test_dangling_dependency_is_never_satisfied() -> None:
    items = [item("a", depends_on=("ghost",))]
    assert compute_ready_items(plan_state="active", items=items) == []


def test_hold_freezes_progress() -> None:
    items = [item("a"), item("b", depends_on=("a",))]
    assert compute_ready_items(plan_state="hold", items=items) == []


def test_cancelling_plan_starts_nothing() -> None:
    items = [item("a"), item("b", depends_on=("a",))]
    assert compute_ready_items(plan_state="cancelling", items=items) == []


@pytest.mark.parametrize("plan_state", ["completed", "partial", "failed", "cancelled"])
def test_non_active_plan_starts_nothing(plan_state: str) -> None:
    assert compute_ready_items(plan_state=plan_state, items=[item("a")]) == []


def test_only_pending_items_are_ready() -> None:
    items = [
        item("a", "completed"),
        item("b", "running"),
        item("c", "waiting"),
        item("d", "fallout"),
        item("e", "rolled_over"),
        item("f", "pending"),
    ]
    assert compute_ready_items(plan_state="active", items=items) == ["f"]


def test_ready_items_follow_input_order() -> None:
    items = [item("z"), item("y"), item("x")]
    assert compute_ready_items(plan_state="active", items=items) == ["z", "y", "x"]


def test_dependency_satisfied_states_constant() -> None:
    assert DEPENDENCY_SATISFIED_STATES == frozenset({"completed", "skipped"})


# --------------------------------------------------------------------------
# Plan / order roll-up
# --------------------------------------------------------------------------


def test_rollup_all_completed() -> None:
    items = [item("a", "completed"), item("b", "completed")]
    assert compute_plan_rollup(plan_state="active", items=items) == "completed"


def test_rollup_partial_with_failures() -> None:
    items = [item("a", "completed"), item("b", "failed")]
    assert compute_plan_rollup(plan_state="active", items=items) == "partial"


def test_rollup_partial_with_skips() -> None:
    items = [item("a", "completed"), item("b", "skipped")]
    assert compute_plan_rollup(plan_state="active", items=items) == "partial"


def test_rollup_failed_with_no_completed() -> None:
    items = [item("a", "failed"), item("b", "failed")]
    assert compute_plan_rollup(plan_state="active", items=items) == "failed"


def test_rollup_terminal_without_completed_or_failed_is_partial() -> None:
    items = [item("a", "skipped"), item("b", "compensated")]
    assert compute_plan_rollup(plan_state="active", items=items) == "partial"


def test_rollup_cancelling_ends_cancelled_when_all_terminal() -> None:
    items = [item("a", "compensated"), item("b", "cancelled")]
    assert compute_plan_rollup(plan_state="cancelling", items=items) == "cancelled"


def test_rollup_cancelling_with_in_flight_items_is_no_change() -> None:
    items = [item("a", "compensated"), item("b", "running")]
    assert compute_plan_rollup(plan_state="cancelling", items=items) is None


def test_rollup_hold_freezes() -> None:
    items = [item("a", "completed"), item("b", "completed")]
    assert compute_plan_rollup(plan_state="hold", items=items) is None


def test_rollup_in_flight_items_never_move_the_plan() -> None:
    for in_flight in sorted(ITEM_IN_FLIGHT_STATES):
        items = [item("a", "completed"), item("b", in_flight)]
        assert compute_plan_rollup(plan_state="active", items=items) is None


def test_rollup_empty_items_never_move_the_plan() -> None:
    assert compute_plan_rollup(plan_state="active", items=[]) is None


def test_plan_jeopardy_rolls_up_from_items() -> None:
    assert compute_plan_jeopardy(items=[item("a", jeopardy=True)]) is True
    assert compute_plan_jeopardy(items=[item("a"), item("b", jeopardy=False)]) is False
    assert compute_plan_jeopardy(items=[]) is False


def test_order_status_counts() -> None:
    items = [
        item("a", "completed"),
        item("b", "running"),
        item("c", "waiting"),
        item("d", "pending"),
        item("e", "failed"),
        item("f", "skipped"),
    ]
    counts = compute_order_status_counts(items=items)
    assert counts.items_total == 6
    assert counts.items_completed == 1
    # running counts running AND waiting — both are in-progress work
    assert counts.items_running == 2
    assert counts.items_pending == 1
    assert counts.items_failed == 1


# --------------------------------------------------------------------------
# Upstream report signal mapping — each row of the table
# --------------------------------------------------------------------------


def test_signal_first_activity_row() -> None:
    running = [item("a", "running"), item("b")]
    assert signal_first_activity(items=running, had_running_before=False) is True
    assert signal_first_activity(items=running, had_running_before=True) is False
    assert signal_first_activity(items=[item("a")], had_running_before=False) is False
    waiting = [item("a", "waiting")]
    assert signal_first_activity(items=waiting, had_running_before=False) is True


def test_signal_work_complete_row() -> None:
    assert signal_work_complete(items=[item("a", "completed"), item("b", "completed")])
    assert not signal_work_complete(
        items=[item("a", "completed"), item("b", "skipped")]
    )
    assert not signal_work_complete(items=[])


def test_signal_work_partial_row() -> None:
    # all terminal, >=1 completed, some failed/skipped, no work left
    assert signal_work_partial(items=[item("a", "completed"), item("b", "failed")])
    assert signal_work_partial(items=[item("a", "completed"), item("b", "skipped")])
    # work left -> no
    assert not signal_work_partial(
        items=[item("a", "completed"), item("b", "failed"), item("c", "pending")]
    )
    # 0 completed -> not partial (that is workFailed territory)
    assert not signal_work_partial(items=[item("a", "failed"), item("b", "skipped")])


def test_signal_work_failed_row() -> None:
    assert signal_work_failed(items=[item("a", "failed"), item("b", "failed")])
    assert not signal_work_failed(items=[item("a", "completed"), item("b", "failed")])
    assert not signal_work_failed(items=[item("a", "failed"), item("b", "pending")])


def test_signal_work_must_stop_row() -> None:
    in_flight = [item("a", "compensated"), item("b", "running")]
    assert signal_work_must_stop(items=in_flight, plan_state="cancelling") is True
    assert signal_work_must_stop(items=[item("a", "waiting")], plan_state="cancelling")
    # cancellation not accepted -> no
    assert signal_work_must_stop(items=in_flight, plan_state="active") is False
    # cancellation accepted but nothing running -> no
    assert (
        signal_work_must_stop(
            items=[item("a", "compensated"), item("b", "cancelled")],
            plan_state="cancelling",
        )
        is False
    )


def test_signal_assessment_complete_row() -> None:
    # pre-PONR compensated/cancelled, post-PONR ran to a natural end
    items = [
        item("a", "compensated", past_ponr=False),
        item("b", "cancelled", past_ponr=False),
        item("c", "completed", past_ponr=True),
    ]
    assert signal_assessment_complete(items=items, plan_state="cancelling") is True
    assert signal_assessment_complete(items=items, plan_state="cancelled") is True
    # a post-PONR item compensated in place violates PONR discipline
    bad = [
        item("a", "compensated", past_ponr=True),
    ]
    assert signal_assessment_complete(items=bad, plan_state="cancelling") is False
    # work left -> no
    assert (
        signal_assessment_complete(
            items=[item("a", "compensated"), item("b", "running")],
            plan_state="cancelling",
        )
        is False
    )
    # cancellation not accepted -> no
    assert (
        signal_assessment_complete(
            items=[item("a", "compensated")], plan_state="active"
        )
        is False
    )


def test_signal_cancellation_confirmed_row() -> None:
    items = [item("a", "compensated"), item("b", "completed")]
    assert signal_cancellation_confirmed(items=items, plan_state="cancelled") is True
    assert signal_cancellation_confirmed(items=items, plan_state="cancelling") is False
    assert (
        signal_cancellation_confirmed(
            items=[item("a", "compensated"), item("b", "running")],
            plan_state="cancelled",
        )
        is False
    )


def test_map_report_signals_applies_the_table_in_order() -> None:
    # first activity: nothing running before, one item now running
    items = [item("a", "running"), item("b")]
    assert map_report_signals(
        items=items, plan_state="active", had_running_before=False
    ) == [SIGNAL_FIRST_ACTIVITY]
    # all complete -> workComplete
    items = [item("a", "completed"), item("b", "completed")]
    assert map_report_signals(
        items=items, plan_state="active", had_running_before=True
    ) == [SIGNAL_WORK_COMPLETE]
    # partial
    items = [item("a", "completed"), item("b", "failed")]
    assert map_report_signals(
        items=items, plan_state="active", had_running_before=True
    ) == [SIGNAL_WORK_PARTIAL]
    # failed
    items = [item("a", "failed"), item("b", "failed")]
    assert map_report_signals(
        items=items, plan_state="active", had_running_before=True
    ) == [SIGNAL_WORK_FAILED]


def test_map_report_signals_cancellation_flow() -> None:
    # cancellation accepted with running items -> workMustStop
    items = [item("a", "compensated"), item("b", "running", past_ponr=True)]
    assert map_report_signals(
        items=items, plan_state="cancelling", had_running_before=True
    ) == [SIGNAL_WORK_MUST_STOP]
    # saga done -> assessmentComplete
    items = [
        item("a", "compensated", past_ponr=False),
        item("b", "completed", past_ponr=True),
    ]
    assert map_report_signals(
        items=items, plan_state="cancelling", had_running_before=True
    ) == [SIGNAL_ASSESSMENT_COMPLETE]
    # plan cancelled -> cancellationConfirmed
    items = [
        item("a", "compensated", past_ponr=False),
        item("b", "completed", past_ponr=True),
    ]
    assert map_report_signals(
        items=items, plan_state="cancelled", had_running_before=True
    ) == [SIGNAL_ASSESSMENT_COMPLETE, SIGNAL_CANCELLATION_CONFIRMED]


def test_report_signals_constant_lists_the_seven_signals() -> None:
    assert REPORT_SIGNALS == (
        SIGNAL_FIRST_ACTIVITY,
        SIGNAL_WORK_COMPLETE,
        SIGNAL_WORK_PARTIAL,
        SIGNAL_WORK_FAILED,
        SIGNAL_WORK_MUST_STOP,
        SIGNAL_ASSESSMENT_COMPLETE,
        SIGNAL_CANCELLATION_CONFIRMED,
    )


# --------------------------------------------------------------------------
# PONR-fact computation — ancestor propagation + monotonicity
# --------------------------------------------------------------------------


def test_past_ponr_own_ponr_step_completed() -> None:
    items = [item("a", "completed", ponr=True)]
    assert compute_past_ponr(item=items[0], items=items) is True


def test_past_ponr_own_ponr_step_not_completed() -> None:
    items = [item("a", "running", ponr=True)]
    assert compute_past_ponr(item=items[0], items=items) is False


def test_past_ponr_ancestor_propagation() -> None:
    a = item("a", "completed", ponr=True)
    b = item("b", "running", depends_on=("a",))
    c = item("c", "pending", depends_on=("b",))
    items = [a, b, c]
    # b's ancestor a is PONR-flagged and completed
    assert compute_past_ponr(item=b, items=items) is True
    # c's transitive ancestor a is PONR-flagged and completed
    assert compute_past_ponr(item=c, items=items) is True


def test_past_ponr_ancestor_not_completed_does_not_propagate() -> None:
    a = item("a", "running", ponr=True)
    b = item("b", "pending", depends_on=("a",))
    items = [a, b]
    assert compute_past_ponr(item=b, items=items) is False


def test_past_ponr_skipped_ancestor_does_not_propagate() -> None:
    # skip makes dependents eligible but is NOT "PONR-flagged and completed"
    a = item("a", "skipped", ponr=True)
    b = item("b", "pending", depends_on=("a",))
    items = [a, b]
    assert compute_past_ponr(item=b, items=items) is False


def test_past_ponr_monotonic_true_only() -> None:
    items = [item("a", "pending")]
    # already true -> stays true regardless of the item's own facts
    assert compute_past_ponr(item=items[0], items=items, already_past_ponr=True) is True
    # the row's monotonic fact alone is enough
    row_true = item("b", "pending", past_ponr=True)
    assert compute_past_ponr(item=row_true, items=items) is True
    # it never flips back
    assert (
        compute_past_ponr(
            item=item("c", "pending"), items=items, already_past_ponr=True
        )
        is True
    )


def test_past_ponr_ancestor_monotonic_fact_propagates() -> None:
    a = item("a", "running", past_ponr=True)  # monotonic fact set earlier
    b = item("b", "pending", depends_on=("a",))
    items = [a, b]
    assert compute_past_ponr(item=b, items=items) is True


def test_past_ponr_cycle_safe() -> None:
    a = item("a", "running", depends_on=("b",))
    b = item("b", "pending", depends_on=("a",))
    items = [a, b]
    # no infinite loop, no false fact
    assert compute_past_ponr(item=a, items=items) is False


def test_past_ponr_dangling_ancestor_ignored() -> None:
    a = item("a", "pending", depends_on=("ghost",))
    assert compute_past_ponr(item=a, items=[a]) is False


def test_ponr_position_pre_at_past() -> None:
    # pre: pending, no PONR fact
    pending = item("a", "pending")
    assert compute_ponr_position(item=pending, items=[pending]) == "pre"
    # pre: a pending item whose own step is PONR-flagged (step not started)
    ponr_pending = item("b", "pending", ponr=True)
    assert compute_ponr_position(item=ponr_pending, items=[ponr_pending]) == "pre"
    # at: the current step IS the PONR-flagged step (in flight)
    at = item("c", "running", ponr=True)
    assert compute_ponr_position(item=at, items=[at]) == "at"
    at_waiting = item("d", "waiting", ponr=True)
    assert compute_ponr_position(item=at_waiting, items=[at_waiting]) == "at"
    # past: the PONR-flagged step completed
    past = item("e", "completed", ponr=True)
    assert compute_ponr_position(item=past, items=[past]) == "past"
    # past: via an ancestor
    anc = item("f", "completed", ponr=True)
    desc = item("g", "running", depends_on=("f",))
    assert compute_ponr_position(item=desc, items=[anc, desc]) == "past"
    # a skipped PONR item never crossed its own PONR
    skipped = item("h", "skipped", ponr=True)
    assert compute_ponr_position(item=skipped, items=[skipped]) == "pre"


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------


def test_item_view_from_row() -> None:
    row = {
        "id": "pi-1",
        "state": "pending",
        "depends_on": ["pi-0"],
        "ponr": True,
        "past_ponr": False,
        "jeopardy": False,
        "service_order_item_id": "soi-1",
        "site_id": "site-a",
        "step_id": "design-connectivity",
    }
    view = ItemView.from_row(row)
    assert view.id == "pi-1"
    assert view.depends_on == ("pi-0",)
    assert view.ponr is True
    assert view.site_id == "site-a"
    assert view.input_fingerprint is None


def test_plan_view_from_row() -> None:
    row = {
        "id": "plan-1",
        "state": "active",
        "generation": 2,
        "jeopardy": False,
        "hold_reason": None,
        "cancellation_ref": None,
        "last_applied_revision_ref": "rev-1",
        "service_order_id": "so-1",
        "product_order_id": "po-1",
    }
    view = PlanView.from_row(row)
    assert view.generation == 2
    assert view.last_applied_revision_ref == "rev-1"


# --------------------------------------------------------------------------
# Task 3.2 — control-callback validation rule table (TM-ORCH-02)
# --------------------------------------------------------------------------

ACCEPT = ControlDecision(accepted=True)


def reject(reason: str) -> ControlDecision:
    return ControlDecision(accepted=False, reason=reason)


# The full command × phase × PONR × terminal matrix, with the expected
# decision for every cell (terminal=False). An "other phase" leg uses a
# phase the execution is never eligible for a control callback in
# (e.g. ``invoke-system``). Check order: terminal → PONR → phase.
EXPECTED_MATRIX: dict[str, dict[str, dict[str, ControlDecision]]] = {
    "cancel": {
        WAIT_FOR_COMPLETION: {
            "pre": ACCEPT,
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        WAIT_FOR_OPERATOR: {
            "pre": ACCEPT,
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        "invoke-system": {
            "pre": reject(REASON_PHASE_NOT_ELIGIBLE),
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
    },
    "compensate": {
        WAIT_FOR_COMPLETION: {
            "pre": ACCEPT,
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        WAIT_FOR_OPERATOR: {
            "pre": ACCEPT,
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        "invoke-system": {
            "pre": reject(REASON_PHASE_NOT_ELIGIBLE),
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
    },
    "amend": {
        WAIT_FOR_COMPLETION: {
            "pre": ACCEPT,
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        WAIT_FOR_OPERATOR: {
            "pre": reject(REASON_PHASE_NOT_ELIGIBLE),
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        "invoke-system": {
            "pre": reject(REASON_PHASE_NOT_ELIGIBLE),
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
    },
    # retry: accepted in wait-for-operator regardless of PONR position (the
    # task text + board m-1122 — PONR governs cancel/amend, not operator
    # retry; the design table's "at/past PONR" wording is challenged on the
    # board). Rejected in every other phase.
    "retry": {
        WAIT_FOR_COMPLETION: {
            "pre": reject(REASON_PHASE_NOT_ELIGIBLE),
            "at": reject(REASON_PHASE_NOT_ELIGIBLE),
            "past": reject(REASON_PHASE_NOT_ELIGIBLE),
        },
        WAIT_FOR_OPERATOR: {
            "pre": ACCEPT,
            "at": ACCEPT,
            "past": ACCEPT,
        },
        "invoke-system": {
            "pre": reject(REASON_PHASE_NOT_ELIGIBLE),
            "at": reject(REASON_PHASE_NOT_ELIGIBLE),
            "past": reject(REASON_PHASE_NOT_ELIGIBLE),
        },
    },
    "skip": {
        WAIT_FOR_COMPLETION: {
            "pre": ACCEPT,
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        WAIT_FOR_OPERATOR: {
            "pre": ACCEPT,
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
        "invoke-system": {
            "pre": reject(REASON_PHASE_NOT_ELIGIBLE),
            "at": reject(REASON_AT_PONR),
            "past": reject(REASON_PAST_PONR),
        },
    },
}

MATRIX_COMMANDS = sorted(EXPECTED_MATRIX)
MATRIX_PHASES = [WAIT_FOR_COMPLETION, WAIT_FOR_OPERATOR, "invoke-system"]
MATRIX_PONR = ["pre", "at", "past"]


@pytest.mark.parametrize("command", MATRIX_COMMANDS)
@pytest.mark.parametrize("phase", MATRIX_PHASES)
@pytest.mark.parametrize("ponr_position", MATRIX_PONR)
def test_control_matrix_terminal_false(
    command: str, phase: str, ponr_position: str
) -> None:
    expected = EXPECTED_MATRIX[command][phase][ponr_position]
    assert validate_control(command, phase, ponr_position, terminal=False) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("command", MATRIX_COMMANDS)
@pytest.mark.parametrize("phase", MATRIX_PHASES)
@pytest.mark.parametrize("ponr_position", MATRIX_PONR)
def test_control_matrix_terminal_true_rejects_everything(
    command: str, phase: str, ponr_position: str
) -> None:
    # a terminal item has no active wait — every command is a no-op + audit
    assert validate_control(command, phase, ponr_position, terminal=True) == reject(  # type: ignore[arg-type]
        REASON_TERMINAL
    )


def test_control_matrix_size_is_the_full_product() -> None:
    # 5 commands × 3 phases × 3 PONR positions × 2 terminal = 90 cells
    assert len(MATRIX_COMMANDS) == 5
    assert len(MATRIX_PHASES) * len(MATRIX_PONR) * 2 * len(MATRIX_COMMANDS) == 90


# The pinned legs called out by the task's verify criteria.


def test_cancel_landing_after_crossing_ponr_is_rejected_saga_never_runs() -> None:
    # the TOCTOU leg: the coordinator's pre-check passed, but the item
    # crossed PONR before the callback landed
    decision = validate_control("cancel", WAIT_FOR_COMPLETION, "past", terminal=False)
    assert decision.accepted is False
    assert decision.reason == REASON_PAST_PONR


def test_amend_landing_after_crossing_ponr_is_rejected() -> None:
    decision = validate_control("amend", WAIT_FOR_COMPLETION, "past", terminal=False)
    assert decision.accepted is False
    assert decision.reason == REASON_PAST_PONR


def test_cancel_at_ponr_is_rejected() -> None:
    decision = validate_control("cancel", WAIT_FOR_COMPLETION, "at", terminal=False)
    assert decision.accepted is False
    assert decision.reason == REASON_AT_PONR


def test_amend_accepted_only_in_wait_for_completion() -> None:
    assert validate_control("amend", WAIT_FOR_COMPLETION, "pre", False).accepted
    assert not validate_control("amend", WAIT_FOR_OPERATOR, "pre", False).accepted
    assert (
        validate_control("amend", WAIT_FOR_OPERATOR, "pre", False).reason
        == REASON_PHASE_NOT_ELIGIBLE
    )


def test_retry_accepted_only_in_wait_for_operator() -> None:
    assert validate_control("retry", WAIT_FOR_OPERATOR, "pre", False).accepted
    assert not validate_control("retry", WAIT_FOR_COMPLETION, "pre", False).accepted
    # retry in the wrong phase is rejected even at/past PONR
    assert (
        validate_control("retry", WAIT_FOR_COMPLETION, "past", False).reason
        == REASON_PHASE_NOT_ELIGIBLE
    )


def test_retry_in_wait_for_operator_past_ponr_is_accepted() -> None:
    # the documented resolution (task text + m-1122): PONR governs
    # cancellation and amendment, not operator retry — a post-PONR item in
    # fallout must remain recoverable, not stuck forever
    assert validate_control("retry", WAIT_FOR_OPERATOR, "past", False).accepted
    assert validate_control("retry", WAIT_FOR_OPERATOR, "at", False).accepted


def test_skip_accepted_in_both_waits_pre_ponr() -> None:
    assert validate_control("skip", WAIT_FOR_COMPLETION, "pre", False).accepted
    assert validate_control("skip", WAIT_FOR_OPERATOR, "pre", False).accepted
    assert not validate_control("skip", WAIT_FOR_COMPLETION, "at", False).accepted


def test_compensate_follows_cancel_window() -> None:
    assert validate_control("compensate", WAIT_FOR_COMPLETION, "pre", False).accepted
    assert validate_control("compensate", WAIT_FOR_OPERATOR, "pre", False).accepted
    assert not validate_control(
        "compensate", WAIT_FOR_COMPLETION, "past", False
    ).accepted


def test_unknown_command_is_rejected_never_guessed() -> None:
    decision = validate_control("explode", WAIT_FOR_OPERATOR, "pre", False)
    assert decision.accepted is False
    assert decision.reason == REASON_UNKNOWN_COMMAND


def test_decision_is_frozen_and_carry_reason() -> None:
    decision = validate_control("cancel", WAIT_FOR_COMPLETION, "pre", False)
    assert decision == ControlDecision(accepted=True, reason=None)
    with pytest.raises(Exception):  # noqa: B017 — frozen dataclass
        decision.accepted = False  # type: ignore[misc]


# --------------------------------------------------------------------------
# Task 3.3 — amendment diff engine + cancellation plan
# --------------------------------------------------------------------------


def plan(
    plan_id: str = "plan-1",
    *,
    state: str = "active",
    generation: int = 1,
    cancellation_ref: str | None = None,
    last_applied_revision_ref: str | None = None,
    hold_reason: str | None = None,
) -> PlanView:
    return PlanView(
        id=plan_id,
        state=state,
        generation=generation,
        cancellation_ref=cancellation_ref,
        last_applied_revision_ref=last_applied_revision_ref,
        hold_reason=hold_reason,
    )


def soi(
    item_id: str,
    fingerprint: str = "fp-1",
    *,
    site_id: str | None = None,
) -> ServiceOrderItemView:
    return ServiceOrderItemView(id=item_id, fingerprint=fingerprint, site_id=site_id)


def planned_item(
    item_id: str,
    soi_id: str,
    state: str = "running",
    *,
    input_fingerprint: str | None = "fp-1",
    depends_on: tuple[str, ...] = (),
    ponr: bool = False,
    past_ponr: bool = False,
    step_id: str = "",
    site_id: str | None = None,
) -> ItemView:
    return ItemView(
        id=item_id,
        state=state,
        depends_on=depends_on,
        ponr=ponr,
        past_ponr=past_ponr,
        service_order_item_id=soi_id,
        step_id=step_id,
        site_id=site_id,
        input_fingerprint=input_fingerprint,
    )


# --- Scenario: "Revision adds a site" -------------------------------------


def test_diff_revision_adds_a_site() -> None:
    # a running plan; the revision adds one site (a new service order item)
    service_order = [soi("soi-1"), soi("soi-2", site_id="site-b")]
    items = [planned_item("pi-1", "soi-1")]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    # the new item is flagged expand-and-add; the existing item is untouched
    assert [entry.service_order_item_id for entry in diff.added] == ["soi-2"]
    assert diff.added[0].action == DIFF_ACTION_EXPAND_AND_ADD
    assert diff.added[0].site_id == "site-b"
    assert diff.changed == ()
    assert diff.removed == ()
    # the plan generation is incremented (OCC-guarded by the caller's Tx)
    p = plan(generation=3)
    assert next_revision_generation(plan=p) == 4


def test_diff_added_entries_carry_no_plan_item() -> None:
    diff = diff_revision(service_order_items=[soi("soi-new")], plan_items=[])
    assert diff.added[0].item_id is None
    assert diff.added[0].state is None
    assert diff.added[0].ponr_position is None


# --- Scenario: "Pre-PONR change amends in place" ---------------------------


def test_diff_pre_ponr_change_amends_in_place() -> None:
    service_order = [soi("soi-1", fingerprint="fp-2")]  # characteristics changed
    items = [planned_item("pi-1", "soi-1", state="running", input_fingerprint="fp-1")]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert len(diff.changed) == 1
    entry = diff.changed[0]
    assert entry.action == DIFF_ACTION_AMEND
    assert entry.item_id == "pi-1"
    assert entry.ponr_position == "pre"
    assert diff.added == ()
    assert diff.removed == ()


def test_diff_pre_ponr_pending_change_amends() -> None:
    # a pending item has no execution yet — the caller amends before start
    service_order = [soi("soi-1", fingerprint="fp-2")]
    items = [planned_item("pi-1", "soi-1", state="pending")]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert diff.changed[0].action == DIFF_ACTION_AMEND


# --- Scenario: "Post-PONR change is realized or rejected" ------------------


def test_diff_post_ponr_change_is_follow_on_or_reject() -> None:
    service_order = [soi("soi-1", fingerprint="fp-2")]
    items = [planned_item("pi-1", "soi-1", state="running", past_ponr=True, ponr=True)]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert len(diff.changed) == 1
    entry = diff.changed[0]
    assert entry.action == DIFF_ACTION_FOLLOW_ON_OR_REJECT
    assert entry.ponr_position == "past"
    # the existing item is unchanged — the diff only classifies
    assert items[0].state == "running"


def test_diff_at_ponr_change_is_follow_on_or_reject() -> None:
    service_order = [soi("soi-1", fingerprint="fp-2")]
    # the item's own step IS the PONR-flagged step, in flight
    items = [planned_item("pi-1", "soi-1", state="running", ponr=True)]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert diff.changed[0].action == DIFF_ACTION_FOLLOW_ON_OR_REJECT
    assert diff.changed[0].ponr_position == "at"


def test_diff_terminal_item_change_is_follow_on_or_reject() -> None:
    # a completed item can never be amended in place — the work is done
    service_order = [soi("soi-1", fingerprint="fp-2")]
    items = [
        planned_item("pi-1", "soi-1", state="completed", past_ponr=True, ponr=True)
    ]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert diff.changed[0].action == DIFF_ACTION_FOLLOW_ON_OR_REJECT


def test_diff_unchanged_item_produces_no_entry() -> None:
    service_order = [soi("soi-1", fingerprint="fp-1")]
    items = [planned_item("pi-1", "soi-1")]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert diff.is_empty


def test_diff_without_input_fingerprint_treats_item_as_unchanged() -> None:
    service_order = [soi("soi-1", fingerprint="fp-2")]
    items = [planned_item("pi-1", "soi-1", input_fingerprint=None)]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert diff.is_empty


# --- Removed items ----------------------------------------------------------


def test_diff_removed_item_before_ponr_cancels() -> None:
    service_order: list[ServiceOrderItemView] = []  # the item was removed
    items = [planned_item("pi-1", "soi-1", state="running")]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert len(diff.removed) == 1
    assert diff.removed[0].action == DIFF_ACTION_CANCEL
    assert diff.removed[0].ponr_position == "pre"


def test_diff_removed_item_past_ponr_is_follow_on_or_reject() -> None:
    service_order: list[ServiceOrderItemView] = []
    items = [planned_item("pi-1", "soi-1", state="running", past_ponr=True)]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert diff.removed[0].action == DIFF_ACTION_FOLLOW_ON_OR_REJECT


def test_diff_removed_pending_item_cancels() -> None:
    service_order: list[ServiceOrderItemView] = []
    items = [planned_item("pi-1", "soi-1", state="pending")]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    assert diff.removed[0].action == DIFF_ACTION_CANCEL


# --- Diff shape / generation / dedupe guard ---------------------------------


def test_diff_shape_is_the_auditable_triple() -> None:
    service_order = [soi("soi-new"), soi("soi-1", fingerprint="fp-2")]
    items = [planned_item("pi-1", "soi-1")]
    diff = diff_revision(service_order_items=service_order, plan_items=items)
    shape = diff.to_dict()
    assert set(shape) == {"added", "changed", "removed"}
    assert len(shape["added"]) == 1
    assert len(shape["changed"]) == 1
    assert shape["removed"] == []
    entry = shape["added"][0]
    assert set(entry) == {
        "service_order_item_id",
        "action",
        "item_id",
        "step_id",
        "state",
        "ponr_position",
        "site_id",
    }


def test_diff_empty() -> None:
    diff = RevisionDiff()
    assert diff.is_empty
    assert diff.to_dict() == {"added": [], "changed": [], "removed": []}


def test_revision_dedupe_guard() -> None:
    p = plan(last_applied_revision_ref="rev-2")
    assert revision_already_applied(plan=p, revision_ref="rev-2") is True
    assert revision_already_applied(plan=p, revision_ref="rev-3") is False
    fresh = plan()
    assert fresh.last_applied_revision_ref is None
    assert revision_already_applied(plan=fresh, revision_ref="rev-1") is False


def test_rejection_report_is_tmf_shaped_and_names_the_item() -> None:
    entries = [
        DiffEntry(
            service_order_item_id="soi-1",
            action=DIFF_ACTION_FOLLOW_ON_OR_REJECT,
            item_id="pi-1",
            step_id="activate-security",
            state="running",
            ponr_position="past",
        )
    ]
    report = build_amendment_rejection_report(revision_ref="rev-2", entries=entries)
    assert report["code"] == "409"
    assert report["reason"] == "AmendmentRejectedPastPONR"
    assert report["status"] == "409"
    assert "pi-1" in report["message"]
    assert "activate-security" in report["message"]
    assert "rev-2" in report["message"]
    # code + reason non-empty per the TMF Error schema
    assert report["code"] and report["reason"]


# --- Scenario: "Cancellation before any item starts" ------------------------


def test_cancellation_before_any_item_starts() -> None:
    items = [
        planned_item("pi-1", "soi-1", state="pending"),
        planned_item("pi-2", "soi-2", state="pending"),
    ]
    result = plan_cancellation(plan=plan(), items=items, cancellation_ref="cancel-1")
    assert result.applicable is True
    assert result.plan_target_state == "cancelling"
    assert result.cancellation_ref == "cancel-1"
    # every item cancelled in-transaction; no execution started
    assert result.cancel_pending == ("pi-1", "pi-2")
    assert result.cancel_callbacks == ()
    assert result.report_items == ()
    # once the in-transaction cancels land, every item is terminal and the
    # plan may end 'cancelled'
    cancelled = [ItemView(id=item.id, state="cancelled") for item in items]
    assert cancellation_finalizable(items=cancelled) is True


# --- Scenario: "Cancellation mid-flight" ------------------------------------


def test_cancellation_mid_flight() -> None:
    items = [
        planned_item("pi-1", "soi-1", state="running"),  # pre-PONR, in flight
        planned_item("pi-2", "soi-2", state="pending"),
        planned_item("pi-3", "soi-3", state="waiting"),  # pre-PONR, in flight
    ]
    result = plan_cancellation(plan=plan(), items=items, cancellation_ref="cancel-1")
    assert result.applicable is True
    assert result.cancel_pending == ("pi-2",)
    # running pre-PONR items get a cancel control callback + compensations
    assert result.cancel_callbacks == ("pi-1", "pi-3")
    assert result.report_items == ()
    assert result.all_terminal is False


def test_cancellation_mid_flight_with_post_ponr_item() -> None:
    items = [
        planned_item("pi-1", "soi-1", state="running", past_ponr=True),
        planned_item("pi-2", "soi-2", state="pending"),
    ]
    result = plan_cancellation(plan=plan(), items=items, cancellation_ref="cancel-1")
    assert result.cancel_pending == ("pi-2",)
    assert result.cancel_callbacks == ()
    # the post-PONR item is reported, never silently cancelled
    assert result.report_items == ("pi-1",)
    assert result.all_terminal is False


def test_cancellation_compensating_item_gets_no_callback() -> None:
    # already on the saga path — reaches a terminal state on its own
    items = [
        planned_item("pi-1", "soi-1", state="compensating"),
        planned_item("pi-2", "soi-2", state="pending"),
    ]
    result = plan_cancellation(plan=plan(), items=items, cancellation_ref="cancel-1")
    assert result.cancel_callbacks == ()
    assert result.report_items == ()
    assert result.cancel_pending == ("pi-2",)


def test_cancellation_terminal_items_need_no_action() -> None:
    items = [
        planned_item("pi-1", "soi-1", state="completed"),
        planned_item("pi-2", "soi-2", state="skipped"),
    ]
    result = plan_cancellation(plan=plan(), items=items, cancellation_ref="cancel-1")
    assert result.cancel_pending == ()
    assert result.cancel_callbacks == ()
    assert result.report_items == ()
    assert result.all_terminal is True


# --- Scenario: "Post-PONR cancellation is reported, not silently dropped" ---


def test_post_ponr_cancellation_is_reported_not_silently_dropped() -> None:
    items = [planned_item("pi-1", "soi-1", state="running", past_ponr=True, ponr=True)]
    result = plan_cancellation(plan=plan(), items=items, cancellation_ref="cancel-1")
    # NOT cancelled in place — reported upstream (workMustStop + PONR facts)
    assert "pi-1" not in result.cancel_pending
    assert "pi-1" not in result.cancel_callbacks
    assert result.report_items == ("pi-1",)
    # the plan does not end 'cancelled' until the item is terminal
    assert result.all_terminal is False
    finished = [ItemView(id="pi-1", state="completed", past_ponr=True)]
    assert cancellation_finalizable(items=finished) is True


# --- Duplicate cancellation / inapplicability -------------------------------


def test_duplicate_cancellation_changes_nothing() -> None:
    # a cancelling plan with the same ref re-enters idempotently; the
    # caller's transaction guards make the re-entry effect-free
    p = plan(state="cancelling", cancellation_ref="cancel-1")
    items = [planned_item("pi-1", "soi-1", state="cancelled")]
    result = plan_cancellation(plan=p, items=items, cancellation_ref="cancel-1")
    assert result.applicable is True
    assert result.cancel_pending == ()
    assert result.cancel_callbacks == ()
    assert result.report_items == ()
    assert result.all_terminal is True
    # a cancelled plan is already done
    done = plan(state="cancelled", cancellation_ref="cancel-1")
    again = plan_cancellation(plan=done, items=items, cancellation_ref="cancel-1")
    assert again.applicable is False
    assert again.reason == CANCEL_REASON_ALREADY_CANCELLED


def test_cancellation_not_applicable_on_hold() -> None:
    # the pinned plan transition is active → cancelling; unhold first
    held = plan(state="hold", hold_reason="ops hold")
    result = plan_cancellation(
        plan=held, items=[planned_item("pi-1", "soi-1")], cancellation_ref="cancel-1"
    )
    assert result.applicable is False
    assert result.reason == CANCEL_REASON_PLAN_NOT_ACTIVE


def test_cancellation_different_ref_in_flight_is_rejected() -> None:
    p = plan(state="cancelling", cancellation_ref="cancel-1")
    result = plan_cancellation(
        plan=p, items=[planned_item("pi-1", "soi-1")], cancellation_ref="cancel-2"
    )
    assert result.applicable is False
    assert result.reason == CANCEL_REASON_DIFFERENT_IN_FLIGHT


def test_cancellation_finalizable_requires_items() -> None:
    assert cancellation_finalizable(items=[]) is False
    assert cancellation_finalizable(items=[ItemView(id="a", state="running")]) is False


def test_cancellation_plan_is_frozen() -> None:
    result = plan_cancellation(
        plan=plan(),
        items=[planned_item("pi-1", "soi-1", state="pending")],
        cancellation_ref="cancel-1",
    )
    assert isinstance(result, CancellationPlan)
    with pytest.raises(Exception):  # noqa: B017 — frozen dataclass
        result.applicable = False  # type: ignore[misc]
