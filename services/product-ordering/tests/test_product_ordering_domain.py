"""Unit tests for :mod:`product_ordering.domain` (tasks 3.1/3.2).

Pure, no I/O. Covers every allowed edge and every 409 case of the state
machine and the signal mapping, the cancellation-record mapping (incl. the
immediate-cancel case), the acceptance rules (natural-key extraction, the two
TM-PO-02 attribute cases, the revision guard, each catalog validation rule)
and the async error-classification predicate.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from galaxy_common.db import OccExhaustedError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_ordering import domain

# --------------------------------------------------------------------------
# 3.1 Order state machine — every allowed edge
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "acknowledged"),
        ("pending", "rejected"),
        ("pending", "cancelled"),
        ("held", "inProgress"),
        ("held", "assessingCancellation"),
        ("held", "pendingCancellation"),
        ("acknowledged", "inProgress"),
        ("acknowledged", "pending"),
        ("acknowledged", "held"),
        ("acknowledged", "rejected"),
        ("acknowledged", "cancelled"),  # immediate cancel (no fulfillment work)
        ("inProgress", "completed"),
        ("inProgress", "failed"),
        ("inProgress", "partial"),
        ("inProgress", "held"),
        ("inProgress", "pending"),
        ("inProgress", "assessingCancellation"),
        ("inProgress", "pendingCancellation"),
        ("assessingCancellation", "pendingCancellation"),
        ("assessingCancellation", "cancelled"),
        ("pendingCancellation", "cancelled"),
    ],
)
def test_allowed_transitions_pass(current: str, target: str) -> None:
    domain.validate_transition(current, target)


@pytest.mark.parametrize("final_state", sorted(domain.FINAL_STATES))
def test_final_states_have_no_outgoing_edges(final_state: str) -> None:
    """The 12-month rule is structural: a final state never moves again —
    every target 409s (T-16)."""
    assert domain.ALLOWED_TRANSITIONS[final_state] == set()
    for target in sorted(domain.STATES):
        with pytest.raises(TmfApiError) as excinfo:
            domain.validate_transition(final_state, target)
        assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
        assert excinfo.value.reason == "StateConflict"


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("acknowledged", "completed"),  # must progress through inProgress
        ("inProgress", "acknowledged"),  # no backwards move
        ("completed", "inProgress"),  # final-state guard
        ("cancelled", "acknowledged"),
        ("held", "completed"),  # a held order cannot complete directly
        ("pendingCancellation", "inProgress"),  # cancellation is one-way
    ],
)
def test_disallowed_transitions_are_409(current: str, target: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_transition(current, target)
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
    assert f"{current} -> {target}" in str(excinfo.value.message)


def test_state_set_is_the_full_11_states() -> None:
    assert len(domain.STATES) == 11
    assert set(domain.ALLOWED_TRANSITIONS) == set(domain.STATES)


def test_every_signal_target_is_an_allowed_transition() -> None:
    """The state machine is the superset guard: every signal's mapped
    transition must be an allowed edge (board m-0285 — the design's §3.1 map
    omitted three edges the §3.2 signal table requires)."""
    for signal, (sources, target) in domain.SIGNAL_TRANSITIONS.items():
        for source in sources:
            assert target in domain.ALLOWED_TRANSITIONS[source], (
                f"signal '{signal}': {source} -> {target} is not an allowed edge"
            )


# --------------------------------------------------------------------------
# 3.2 Status-signal mapping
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


@pytest.mark.parametrize("signal", sorted(domain.SIGNAL_TRANSITIONS))
def test_any_state_changing_report_while_held_is_409(signal: str) -> None:
    """No signal lists ``held`` — a report while held is a 409 and the order
    is unchanged (the spec's held-frozen scenario)."""
    with pytest.raises(TmfApiError) as excinfo:
        domain.map_signal(signal, "held")
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
    assert "held" in str(excinfo.value.message)


@pytest.mark.parametrize(
    ("signal", "current"),
    [
        ("firstActivity", "inProgress"),  # already in progress
        ("firstActivity", "completed"),  # final state
        ("workComplete", "acknowledged"),  # work never started
        ("cancellationConfirmed", "acknowledged"),  # no cancellation pending
        ("informationProvided", "acknowledged"),  # not pending
        ("assessmentComplete", "pendingCancellation"),  # assessment done
    ],
)
def test_report_whose_source_state_is_not_allowed_is_409(
    signal: str, current: str
) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.map_signal(signal, current)
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT


def test_unknown_signal_is_400() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.map_signal("teleport", "acknowledged")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION


# --------------------------------------------------------------------------
# 3.3 Cancellation plan
# --------------------------------------------------------------------------


def test_cancel_acknowledged_order_is_immediate() -> None:
    plan = domain.plan_cancellation("acknowledged")
    assert plan.order_target == "cancelled"
    assert plan.record_state == "done"
    assert plan.immediate is True


def test_cancel_in_progress_order_waits_for_confirmation() -> None:
    plan = domain.plan_cancellation("inProgress")
    assert plan.order_target == "pendingCancellation"
    assert plan.record_state == "inProgress"
    assert plan.immediate is False


def test_cancel_held_order_moves_to_pending_cancellation() -> None:
    """A hold freezes reports, not cancellation (held keeps its cancellation
    edges)."""
    plan = domain.plan_cancellation("held")
    assert plan.order_target == "pendingCancellation"


@pytest.mark.parametrize("final_state", sorted(domain.FINAL_STATES))
def test_cancel_final_state_is_409(final_state: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.plan_cancellation(final_state)
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT


def test_cancel_from_a_cancellation_state_is_409() -> None:
    for state in ("assessingCancellation", "pendingCancellation"):
        with pytest.raises(TmfApiError) as excinfo:
            domain.plan_cancellation(state)
        assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT


# --------------------------------------------------------------------------
# 3.4 Acceptance rules — natural key
# --------------------------------------------------------------------------


def test_extract_external_id_prefers_the_product_order_entry() -> None:
    entries = [
        {"externalIdentifierType": "OrderItem", "id": "item-ext"},
        {"externalIdentifierType": "ProductOrder", "id": "ext-1"},
    ]
    assert domain.extract_external_id(entries) == "ext-1"


def test_extract_external_id_falls_back_to_the_first_entry() -> None:
    entries = [{"externalIdentifierType": "SomethingElse", "id": "ext-2"}]
    assert domain.extract_external_id(entries) == "ext-2"


def test_extract_external_id_absent_is_none() -> None:
    assert domain.extract_external_id(None) is None
    assert domain.extract_external_id([]) is None
    assert domain.extract_external_id("not-a-list") is None


def test_async_missing_external_id_attribute_is_permanent_400() -> None:
    """TM-PO-02 case 1: the attribute is required on the async entry —
    absent → permanent 400-class rejection (logged + acked)."""
    with pytest.raises(TmfApiError) as excinfo:
        domain.require_external_id_attribute(None, "ext-1")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert domain.is_permanent(excinfo.value)


def test_async_mismatched_external_id_attribute_is_permanent_400() -> None:
    """TM-PO-02 case 2: attribute/body mismatch → 400."""
    with pytest.raises(TmfApiError) as excinfo:
        domain.require_external_id_attribute("ext-1", "ext-2")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert domain.is_permanent(excinfo.value)


def test_async_matching_attribute_returns_the_key() -> None:
    assert domain.require_external_id_attribute("ext-1", "ext-1") == "ext-1"
    # A keyless body with a present attribute: the attribute is authoritative.
    assert domain.require_external_id_attribute("ext-1", None) == "ext-1"


def test_revision_on_final_state_is_409() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_revision_target("completed")
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT


def test_revision_on_in_flight_state_passes() -> None:
    for state in ("acknowledged", "inProgress", "held", "pending"):
        domain.validate_revision_target(state)


def test_past_ponr_without_active_cancellation_is_409() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.require_active_cancellation_for_past_ponr(True, False)
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT


def test_past_ponr_with_active_cancellation_passes() -> None:
    domain.require_active_cancellation_for_past_ponr(True, True)
    domain.require_active_cancellation_for_past_ponr(False, False)


def test_cancellation_confirmed_with_past_ponr_does_not_transition() -> None:
    """The PONR fact is reported, never a silent ``cancelled`` (D7): a
    ``cancellationConfirmed`` signal carrying ``pastPONR: true`` stays
    ``pendingCancellation``; any other signal transitions normally."""
    assert domain.past_ponr_transitions("cancellationConfirmed", True) is False
    assert domain.past_ponr_transitions("cancellationConfirmed", False) is True
    assert domain.past_ponr_transitions("firstActivity", True) is True
    assert domain.past_ponr_transitions("workComplete", False) is True


# --------------------------------------------------------------------------
# 3.4/§4 Catalog validation rules
# --------------------------------------------------------------------------

_ACTIVE_VERSION: dict[str, Any] = {
    "id": "6b1c2d3e-0000-4000-8000-000000000001",
    "version": "1",
    "lifecycle_status": "active",
    "characteristics": (
        {
            "name": "bandwidthMbps",
            "valueType": "integer",
            "required": True,
            "cardinality": {"min": 1, "max": 1},
            "constraints": {"minValue": 10, "maxValue": 1000},
        },
        {
            "name": "color",
            "valueType": "string",
            "required": False,
            "cardinality": {"min": 0, "max": 1},
            "constraints": {"allowedValues": ["blue", "red"]},
        },
    ),
}


def _validate_item(
    characteristics: list[Any], spec_version: str | None = "1", action: str = "add"
) -> None:
    domain.validate_item_version(
        item_label="productOrderItem[1]",
        spec_ref={"id": _ACTIVE_VERSION["id"], "version": spec_version},
        version=_ACTIVE_VERSION,
        action=action,
    )
    domain.validate_characteristics(
        item_label="productOrderItem[1]",
        characteristics=characteristics,
        definitions=_ACTIVE_VERSION["characteristics"],
    )


def test_valid_item_passes() -> None:
    _validate_item(
        [
            {"name": "bandwidthMbps", "value": 1000},
            {"name": "color", "value": "blue"},
        ]
    )


def test_non_active_version_is_400_naming_the_state() -> None:
    draft = {**_ACTIVE_VERSION, "lifecycle_status": "draft"}
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_item_version(
            item_label="productOrderItem[1]",
            spec_ref={"id": draft["id"]},
            version=draft,
            action="add",
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "draft" in str(excinfo.value.message)
    assert "productOrderItem[1]" in str(excinfo.value.message)


def test_version_string_mismatch_is_400() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_item_version(
            item_label="productOrderItem[1]",
            spec_ref={"id": _ACTIVE_VERSION["id"], "version": "2"},
            version=_ACTIVE_VERSION,
            action="add",
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "does not exist" in str(excinfo.value.message)


# --------------------------------------------------------------------------
# Action-aware version-state rule (allow-retired-versions-for-lifecycle-orders
# — the full state × action matrix; LLD §1)
# --------------------------------------------------------------------------

_ACTIONS = ("add", "modify", "delete", "noChange")


@pytest.mark.parametrize("action", _ACTIONS)
def test_active_version_passes_any_action(action: str) -> None:
    domain.validate_item_version(
        item_label="productOrderItem[0]",
        spec_ref={"id": _ACTIVE_VERSION["id"], "version": "1"},
        version=_ACTIVE_VERSION,
        action=action,
    )


@pytest.mark.parametrize("action", ("modify", "delete"))
def test_retired_version_passes_lifecycle_actions(action: str) -> None:
    """A lifecycle action against the installed base may cite a retired
    version (the version-string check still applies after the state rule)."""
    retired = {**_ACTIVE_VERSION, "lifecycle_status": "retired"}
    domain.validate_item_version(
        item_label="productOrderItem[0]",
        spec_ref={"id": retired["id"], "version": "1"},
        version=retired,
        action=action,
    )


@pytest.mark.parametrize("action", ("add", "noChange"))
def test_retired_version_rejects_new_sales_actions_with_the_reason(action: str) -> None:
    """400 InvalidInput naming item, version, state ``retired`` and the
    reason; the stable substrings the ops view and tests assert on."""
    retired = {**_ACTIVE_VERSION, "lifecycle_status": "retired"}
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_item_version(
            item_label="productOrderItem[1]",
            spec_ref={"id": retired["id"], "version": "1"},
            version=retired,
            action=action,
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    message = str(excinfo.value.message)
    assert "productOrderItem[1]" in message
    assert retired["id"] in message
    assert "which is in state 'retired'" in message
    assert "not available for new sales" in message
    assert f"(item action '{action}')" in message
    # The rendered message matches the contract example's shape exactly.
    assert message == (
        f"productOrderItem[1] references product specification version "
        f"'{retired['id']}' which is in state 'retired'; retired versions are "
        f"not available for new sales (item action '{action}')"
    )


@pytest.mark.parametrize("state", ("draft", "test"))
@pytest.mark.parametrize("action", _ACTIONS)
def test_draft_and_test_versions_reject_every_action_byte_identically(
    state: str, action: str
) -> None:
    """The relaxation is only for ``retired``: the draft/test message stays
    byte-identical to the delivered one (the contract's ``nonActiveVersion``
    example pins it) for **every** action — the delivered branch was not
    re-worded."""
    version = {**_ACTIVE_VERSION, "lifecycle_status": state}
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_item_version(
            item_label="productOrderItem[1]",
            spec_ref={"id": version["id"], "version": "1"},
            version=version,
            action=action,
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert str(excinfo.value.message) == (
        f"productOrderItem[1] references product specification version "
        f"'{version['id']}' which is in state '{state}'; only 'active' "
        "versions may be referenced"
    )


def test_retired_with_mismatched_version_string_still_rejected() -> None:
    """retired + modify/delete with a mismatched ``version`` string: the state
    rule passes, the version-string check still rejects ("…at a version that
    does not exist")."""
    retired = {**_ACTIVE_VERSION, "lifecycle_status": "retired"}
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_item_version(
            item_label="productOrderItem[0]",
            spec_ref={"id": retired["id"], "version": "2"},
            version=retired,
            action="modify",
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "does not exist" in str(excinfo.value.message)


def test_retired_new_sales_rejection_fires_before_the_version_string_check() -> None:
    """State/action rule first: retired + add with a mismatched string gets
    the new-sales rejection (not the version-string one) — either way a 400
    and nothing stored."""
    retired = {**_ACTIVE_VERSION, "lifecycle_status": "retired"}
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_item_version(
            item_label="productOrderItem[0]",
            spec_ref={"id": retired["id"], "version": "2"},
            version=retired,
            action="add",
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "not available for new sales" in str(excinfo.value.message)


def test_missing_required_characteristic_is_400_naming_it() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        _validate_item([])
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "bandwidthMbps" in str(excinfo.value.message)


def test_value_type_mismatch_is_400() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        _validate_item([{"name": "bandwidthMbps", "value": "fast"}])
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "valueType" in str(excinfo.value.message)


def test_out_of_range_value_is_400_naming_the_range() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        _validate_item([{"name": "bandwidthMbps", "value": 5000}])
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "outside the allowed range" in str(excinfo.value.message)


def test_value_outside_allowed_values_is_400() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        _validate_item(
            [
                {"name": "bandwidthMbps", "value": 100},
                {"name": "color", "value": "green"},
            ]
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "color" in str(excinfo.value.message)


def test_cardinality_violation_is_400() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        _validate_item(
            [
                {"name": "bandwidthMbps", "value": 100},
                {"name": "bandwidthMbps", "value": 200},
            ]
        )
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "at most 1" in str(excinfo.value.message)


def test_boolean_is_not_an_integer() -> None:
    with pytest.raises(TmfApiError):
        _validate_item([{"name": "bandwidthMbps", "value": True}])


# --------------------------------------------------------------------------
# 3.5 Async error classification
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409])
def test_tmf_4xx_statuses_are_permanent(status: int) -> None:
    kind = {
        400: TmfErrorKind.VALIDATION,
        401: TmfErrorKind.AUTHENTICATION,
        403: TmfErrorKind.AUTHORIZATION,
        404: TmfErrorKind.NOT_FOUND,
        409: TmfErrorKind.STATE_CONFLICT,
    }[status]
    assert domain.is_permanent(TmfApiError(kind))


def test_503_and_unexpected_errors_are_transient() -> None:
    assert not domain.is_permanent(
        TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="CatalogUnavailable")
    )
    assert not domain.is_permanent(OccExhaustedError(attempts=5))
    assert not domain.is_permanent(RuntimeError("boom"))
    assert not domain.is_permanent(psycopg.OperationalError("connection lost"))
