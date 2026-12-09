"""Domain tests: the TMF641 state machine, signal mapping, cancellation plan,
decomposition rules (ordering, failure reasons, revision diff, state gate
TM-SO-01), the async classification predicate and the TM-SO-02 UUID
validation. Pure — no I/O, no fakes."""

from __future__ import annotations

from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from service_ordering import domain

# --------------------------------------------------------------------------
# 3.1 State machine — every allowed edge
# --------------------------------------------------------------------------

ALLOWED_EDGES: list[tuple[str, str]] = [
    ("pending", "acknowledged"),
    ("pending", "rejected"),
    ("pending", "cancelled"),
    ("pending", "inProgress"),
    ("held", "inProgress"),
    ("held", "assessingCancellation"),
    ("held", "pendingCancellation"),
    ("acknowledged", "inProgress"),
    ("acknowledged", "pending"),
    ("acknowledged", "held"),
    ("acknowledged", "rejected"),
    ("acknowledged", "cancelled"),  # the immediate-cancel edge (D8)
    ("inProgress", "completed"),
    ("inProgress", "failed"),
    ("inProgress", "partial"),
    ("inProgress", "held"),
    ("inProgress", "pending"),
    ("inProgress", "rejected"),
    ("inProgress", "assessingCancellation"),
    ("inProgress", "pendingCancellation"),
    ("assessingCancellation", "pendingCancellation"),
    ("assessingCancellation", "cancelled"),
    ("pendingCancellation", "cancelled"),
    ("pendingCancellation", "assessingCancellation"),
]


@pytest.mark.parametrize(("current", "target"), ALLOWED_EDGES)
def test_allowed_edge_passes(current: str, target: str) -> None:
    domain.validate_transition(current, target)  # no raise


@pytest.mark.parametrize("final_state", sorted(domain.FINAL_STATES))
def test_final_states_have_no_outgoing_edges(final_state: str) -> None:
    """The final-state guard (T-16): no transition leaves a final state."""
    assert domain.ALLOWED_TRANSITIONS[final_state] == set()
    for target in sorted(domain.STATES):
        with pytest.raises(TmfApiError) as exc_info:
            domain.validate_transition(final_state, target)
        assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


def test_disallowed_edges_raise_409() -> None:
    disallowed = [
        ("acknowledged", "completed"),  # no skipping progression
        ("acknowledged", "assessingCancellation"),
        ("inProgress", "acknowledged"),
        ("pending", "held"),
        ("held", "completed"),  # a hold does not complete work
        ("cancelled", "inProgress"),  # the spec's invalid-transition scenario
        ("completed", "inProgress"),
    ]
    for current, target in disallowed:
        with pytest.raises(TmfApiError) as exc_info:
            domain.validate_transition(current, target)
        assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
        assert f"{current} -> {target}" in (exc_info.value.message or "")


def test_state_set_is_the_full_11_state_set() -> None:
    assert domain.STATES == frozenset(
        {
            "pending",
            "held",
            "acknowledged",
            "inProgress",
            "assessingCancellation",
            "pendingCancellation",
            "partial",
            "completed",
            "failed",
            "rejected",
            "cancelled",
        }
    )
    assert set(domain.ALLOWED_TRANSITIONS) == domain.STATES


# --------------------------------------------------------------------------
# 3.2 Signal mapping — every mapping and its 409 cases
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("signal", "current", "target"),
    [
        ("firstActivity", "acknowledged", "inProgress"),
        ("workComplete", "inProgress", "completed"),
        ("workFailed", "inProgress", "failed"),
        ("workPartial", "inProgress", "partial"),
        ("informationRequired", "acknowledged", "pending"),
        ("informationRequired", "inProgress", "pending"),
        ("informationProvided", "pending", "inProgress"),
        ("orderRejected", "acknowledged", "rejected"),
        ("orderRejected", "inProgress", "rejected"),
        ("workMustStop", "pendingCancellation", "assessingCancellation"),
        ("assessmentComplete", "assessingCancellation", "pendingCancellation"),
        ("cancellationConfirmed", "pendingCancellation", "cancelled"),
    ],
)
def test_signal_mapping(signal: str, current: str, target: str) -> None:
    assert domain.map_signal(signal, current) == target


def test_unknown_signal_is_400() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.map_signal("teleport", "acknowledged")
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


@pytest.mark.parametrize(
    ("signal", "current"),
    [
        ("firstActivity", "inProgress"),  # already active
        ("firstActivity", "completed"),  # final state
        ("workComplete", "acknowledged"),  # no work yet
        ("cancellationConfirmed", "acknowledged"),  # no cancellation in flight
        ("informationProvided", "acknowledged"),  # not pending
        ("workMustStop", "inProgress"),  # not in a cancellation state
    ],
)
def test_signal_from_disallowed_state_is_409(signal: str, current: str) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.map_signal(signal, current)
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


@pytest.mark.parametrize("signal", sorted(domain.SIGNAL_TRANSITIONS))
def test_held_rejects_every_state_changing_report(signal: str) -> None:
    """The held freeze (the spec scenario): no signal lists ``held`` — any
    state-changing report while held is a 409 and the state remains held."""
    with pytest.raises(TmfApiError) as exc_info:
        domain.map_signal(signal, "held")
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    assert "held" in (exc_info.value.message or "").lower()


# --------------------------------------------------------------------------
# PONR facts (per item — orthogonal, monotonic)
# --------------------------------------------------------------------------


def test_ponr_item_ids_must_belong_to_the_service_order() -> None:
    domain.validate_ponr_item_ids(["item-1", "item-2"], {"item-1", "item-2"})  # ok
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_ponr_item_ids(["item-9"], {"item-1", "item-2"})
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert "item-9" in (exc_info.value.message or "")


def test_ponr_report_entry_shape() -> None:
    entry = domain.ponr_report_entry(
        reported_by="cosmos",
        details="crew dispatched",
        reported_at="2026-12-06T18:00:00Z",
    )
    assert entry == {
        "reportedAt": "2026-12-06T18:00:00Z",
        "reportedBy": "cosmos",
        "details": "crew dispatched",
    }
    minimal = domain.ponr_report_entry(
        reported_by=None, details=None, reported_at="2026-12-06T18:00:00Z"
    )
    assert minimal == {"reportedAt": "2026-12-06T18:00:00Z"}


# --------------------------------------------------------------------------
# 3.3 Cancellation-state mapping
# --------------------------------------------------------------------------


def test_immediate_cancel_case() -> None:
    """``acknowledged`` (no fulfillment work) → ``cancelled`` immediately;
    the record goes ``accepted`` → ``done`` in the same transaction (the
    three-event case)."""
    plan = domain.plan_cancellation("acknowledged")
    assert plan.order_target == "cancelled"
    assert plan.record_state == "done"
    assert plan.immediate is True
    # ``pending`` carries no fulfillment work either.
    plan = domain.plan_cancellation("pending")
    assert plan.order_target == "cancelled"
    assert plan.immediate is True


def test_in_progress_moves_to_pending_cancellation() -> None:
    plan = domain.plan_cancellation("inProgress")
    assert plan.order_target == "pendingCancellation"
    assert plan.record_state == "inProgress"
    assert plan.immediate is False
    # ``held`` keeps its outgoing cancellation edge (a hold freezes reports,
    # not cancellation).
    plan = domain.plan_cancellation("held")
    assert plan.order_target == "pendingCancellation"


@pytest.mark.parametrize("final_state", sorted(domain.FINAL_STATES))
def test_cancellation_of_a_final_state_is_409(final_state: str) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.plan_cancellation(final_state)
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


@pytest.mark.parametrize("state", ["assessingCancellation", "pendingCancellation"])
def test_cancellation_states_are_409_defensive(state: str) -> None:
    """An active cancellation record exists — the caller's active-cancellation
    check 409s first; the plan is a defensive fallback."""
    with pytest.raises(TmfApiError) as exc_info:
        domain.plan_cancellation(state)
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


def test_ponr_blocked_row() -> None:
    """The §3.3 last row: **any item past PONR** blocks the cancellation
    regardless of state — the caller writes the record with the ponr_report
    attached, changes no state and publishes no events."""
    for state in ("acknowledged", "inProgress", "pending", "held"):
        outcome = domain.cancellation_outcome(state, any_item_past_ponr=True)
        assert isinstance(outcome, domain.PonrBlocked)
    # Without the PONR fact the state mapping applies.
    assert isinstance(
        domain.cancellation_outcome("acknowledged", any_item_past_ponr=False),
        domain.CancellationPlan,
    )


# --------------------------------------------------------------------------
# 3.4 Decomposition rules — state gate (TM-SO-01)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [
        # cancellation states
        "assessingCancellation",
        "pendingCancellation",
        # final states
        "completed",
        "failed",
        "partial",
        "rejected",
        "cancelled",
    ],
)
def test_state_gate_blocks_cancellation_and_final_states(state: str) -> None:
    """TM-SO-01: a delayed or redelivered create event arriving after
    cancellation finds the order in a cancellation/final state and creates
    nothing (no run row, no service orders, no events)."""
    assert domain.is_decomposition_blocked(state) is True


@pytest.mark.parametrize("state", ["pending", "held", "acknowledged", "inProgress"])
def test_state_gate_allows_active_states(state: str) -> None:
    assert domain.is_decomposition_blocked(state) is False


def test_state_gate_message_names_the_order_state() -> None:
    message = domain.decomposition_blocked_message("po-1", "cancelled")
    assert "po-1" in message
    assert "cancelled" in message


# --------------------------------------------------------------------------
# 3.4 Decomposition rules — failure-reason mapping
# --------------------------------------------------------------------------


def test_failure_reason_no_active_rule() -> None:
    reason = domain.failure_reason(
        "NO_ACTIVE_RULE", product_specification_version_id="psv-3"
    )
    assert "no applicable rule" in reason
    assert "psv-3" in reason


def test_failure_reason_no_applicable_rule() -> None:
    reason = domain.failure_reason("NO_APPLICABLE_RULE")
    assert reason == "no rule condition matched"


def test_failure_reason_not_fulfillable() -> None:
    reason = domain.failure_reason("NOT_FULFILLABLE", service_specification_id="ss-x")
    assert "ss-x" in reason
    assert "not fulfillable" in reason


def test_failure_reason_unknown_code_raises() -> None:
    with pytest.raises(ValueError):
        domain.failure_reason("SOMETHING_ELSE")


# --------------------------------------------------------------------------
# 3.4 Decomposition rules — the revision-diff rule (D10)
# --------------------------------------------------------------------------


def _current(
    item_id: str,
    source_item: str,
    spec: str,
    site: str | None,
    characteristics: dict[str, Any],
    past_ponr: bool = False,
) -> domain.CurrentItem:
    return domain.CurrentItem(
        id=item_id,
        product_order_item_id=source_item,
        service_specification_id=spec,
        site_id=site,
        characteristics=characteristics,
        past_ponr=past_ponr,
    )


def _desired(
    source_item: str,
    spec: str,
    site: str | None,
    characteristics: dict[str, Any],
) -> domain.DesiredItem:
    return domain.DesiredItem(
        product_order_item_id=source_item,
        service_specification_id=spec,
        service_role="CFS",
        site_id=site,
        rule_version_id="rv-1",
        rule_version_number=1,
        characteristics=characteristics,
    )


def test_diff_unchanged_items_are_untouched() -> None:
    current = [_current("i-1", "1", "ss-1", "site-a", {"bandwidthMbps": 500})]
    desired = [_desired("1", "ss-1", "site-a", {"bandwidthMbps": 500})]
    diff = domain.diff_revision(current, desired, "rev-1")
    assert diff.outcome == "reported"  # nothing changed or added
    assert diff.actions == []
    assert diff.report[0]["outcome"] == "unchanged"


def test_diff_new_items_are_added() -> None:
    current = [_current("i-1", "1", "ss-1", "site-a", {"bandwidthMbps": 500})]
    desired = [
        _desired("1", "ss-1", "site-a", {"bandwidthMbps": 500}),
        _desired("1", "ss-1", "site-b", {"bandwidthMbps": 500}),  # new site
    ]
    diff = domain.diff_revision(current, desired, "rev-1")
    assert diff.outcome == "updated"
    assert len(diff.actions) == 1
    assert diff.actions[0].kind == "insert"
    assert diff.actions[0].action == "add"
    outcomes = [entry["outcome"] for entry in diff.report]
    assert outcomes == ["unchanged", "added"]


def test_diff_pre_ponr_changes_update_in_place_stamped() -> None:
    current = [_current("i-1", "1", "ss-1", "site-a", {"bandwidthMbps": 500})]
    desired = [_desired("1", "ss-1", "site-a", {"bandwidthMbps": 1000})]
    diff = domain.diff_revision(current, desired, "rev-1")
    assert diff.outcome == "updated"
    assert len(diff.actions) == 1
    action = diff.actions[0]
    assert action.kind == "update"
    assert action.item_id == "i-1"
    assert action.action == "modify"
    assert action.desired.characteristics == {"bandwidthMbps": 1000}
    assert diff.report[0]["outcome"] == "updated"


def test_diff_pre_ponr_removals_update_in_place() -> None:
    """A current item the revision no longer wants, before PONR → updated in
    place (action ``delete``), stamped with the revision id."""
    current = [
        _current("i-1", "1", "ss-1", "site-a", {"bandwidthMbps": 500}),
        _current("i-2", "1", "ss-rfs-1", None, {}),
    ]
    desired = [_desired("1", "ss-1", "site-a", {"bandwidthMbps": 500})]
    diff = domain.diff_revision(current, desired, "rev-1")
    assert diff.outcome == "updated"
    removals = [a for a in diff.actions if a.action == "delete"]
    assert len(removals) == 1
    assert removals[0].item_id == "i-2"


def test_diff_post_ponr_items_are_never_modified() -> None:
    """The spec scenario: an item past PONR is **not** modified — the
    situation is reported for follow-on handling."""
    current = [
        _current("i-1", "1", "ss-1", "site-a", {"bandwidthMbps": 500}, past_ponr=True),
    ]
    desired = [_desired("1", "ss-1", "site-a", {"bandwidthMbps": 1000})]
    diff = domain.diff_revision(current, desired, "rev-1")
    assert diff.outcome == "reported"  # nothing modified
    assert diff.actions == []
    assert diff.report[0]["outcome"] == "reported"
    assert diff.report[0]["details"]


def test_diff_all_past_ponr_is_reported_not_amendable() -> None:
    """The spec scenario: an order whose items are all reported past PONR is
    reported as **not amendable in place** (outcome ``reported``), nothing
    modified."""
    current = [
        _current("i-1", "1", "ss-1", "site-a", {"bandwidthMbps": 500}, past_ponr=True),
        _current("i-2", "1", "ss-rfs-1", None, {}, past_ponr=True),
    ]
    desired = [
        _desired("1", "ss-1", "site-a", {"bandwidthMbps": 1000}),
        _desired("1", "ss-rfs-1", None, {"x": 1}),
    ]
    diff = domain.diff_revision(current, desired, "rev-1")
    assert diff.outcome == "reported"
    assert diff.actions == []
    assert all(entry["outcome"] == "reported" for entry in diff.report)


def test_diff_match_key_is_source_item_plus_spec_plus_site() -> None:
    """The T-26 guard: a result matching on spec+site but a **different**
    source item is a new item, not an update of the other one."""
    current = [_current("i-1", "1", "ss-1", "site-a", {"bandwidthMbps": 500})]
    desired = [_desired("2", "ss-1", "site-a", {"bandwidthMbps": 500})]
    diff = domain.diff_revision(current, desired, "rev-1")
    outcomes = sorted(entry["outcome"] for entry in diff.report)
    assert outcomes == ["added", "updated"]  # i-1 removed (delete), new added


# --------------------------------------------------------------------------
# 3.6 Async classification
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409])
def test_permanent_statuses(status: int) -> None:
    exc = TmfApiError(TmfErrorKind(status))
    assert domain.is_permanent(exc) is True


def test_503_is_transient() -> None:
    """A dependency/policy/OCC 503 is transient: raise → SQS redelivery."""
    assert (
        domain.is_permanent(TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)) is False
    )


def test_unexpected_exceptions_are_transient() -> None:
    assert domain.is_permanent(RuntimeError("boom")) is False
    assert domain.is_permanent(ValueError("boom")) is False


def test_committed_business_failure_is_permanent() -> None:
    """A business decomposition failure (400-class) is a **committed result**
    — the consumer acks it (redelivery cannot help; the run row already
    exists)."""
    exc = TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message="decomposition failed for product order 'po-1'",
    )
    assert domain.is_permanent(exc) is True


# --------------------------------------------------------------------------
# TM-SO-02: productOrderId boundary validation
# --------------------------------------------------------------------------


def test_valid_uuid_passes_and_canonicalises() -> None:
    value = "a1b2c3d4-0000-4000-8000-000000000001"
    assert domain.validate_product_order_id(value) == value
    # A brace/urn form still parses but canonicalises.
    assert (
        domain.canonical_product_order_id("{A1B2C3D4-0000-4000-8000-000000000001}")
        == value
    )


@pytest.mark.parametrize(
    "value",
    [
        "",  # empty
        "../admin",  # traversal
        "a/b",  # path separator
        "..%2F",  # encoded traversal
        "not-a-uuid",  # garbage
        "a1b2c3d4-0000-4000-8000-00000000000",  # too short
        "1",  # bare number
        "a1b2c3d4-0000-4000-8000-000000000001/../../other",  # traversal suffix
    ],
)
def test_traversal_shaped_ids_are_rejected_400(value: str) -> None:
    """TM-SO-02: a non-UUID value — including anything containing ``/``,
    ``..`` or other path-significant characters — is rejected at every
    boundary with a TMF 400 naming the field, before any outbound call."""
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_product_order_id(value)
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert "productOrderId" in (exc_info.value.message or "")


def test_field_name_is_reported() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_product_order_id("bad", field_name="orderid")
    assert "orderid" in (exc_info.value.message or "")
