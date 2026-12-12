"""Domain-logic tests (tasks 3.1-3.3) — pure functions, no I/O.

Task 3.1: every allowed and every rejected item/plan transition, the
ready-item rules (hold freeze, skip eligibility, cancelling), each
signal-mapping row, and the ancestor-PONR propagation incl. monotonicity.

Task 3.2: the full command × phase × PONR × terminal matrix (every accept
window and every reject condition, incl. cancel/amend landing after the
item crossed PONR — the saga never runs).
"""

from __future__ import annotations

import itertools

import pytest

from orchestration.domain import (
    DEPENDENCY_SATISFIED_STATES,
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
    ControlDecision,
    ItemView,
    PlanView,
    can_transition_item,
    can_transition_plan,
    compute_order_status_counts,
    compute_past_ponr,
    compute_plan_jeopardy,
    compute_plan_rollup,
    compute_ponr_position,
    compute_ready_items,
    map_report_signals,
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
