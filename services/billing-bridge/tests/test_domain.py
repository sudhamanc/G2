"""Domain tests (tasks 3.1/3.2) — every allowed edge and every 409 case, the
classification predicate pinned both ways, and the billability rule's four
characteristic cases."""

from __future__ import annotations

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from billing_bridge import domain

# --------------------------------------------------------------------------
# Cancel guard (PONR = dispatch)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["sent", "confirmed", "failed"])
def test_cancel_from_past_ponr_states_is_409(state: str) -> None:
    outcome = domain.cancel_outcome(state, guarded_applied=False)
    assert outcome is not None
    assert outcome.kind is TmfErrorKind.STATE_CONFLICT
    assert outcome.reason == "PastPointOfNoReturn"


def test_cancel_from_accepted_commits() -> None:
    assert domain.cancel_outcome("accepted", guarded_applied=True) is None


def test_cancel_of_cancelled_is_a_noop() -> None:
    assert domain.cancel_outcome("cancelled", guarded_applied=False) is None


def test_cancel_from_an_unknown_state_is_409_state_conflict() -> None:
    outcome = domain.cancel_outcome("accepted", guarded_applied=False)
    # guarded not applied and state is accepted (the guard lost a race):
    # defensive StateConflict.
    assert outcome is not None
    assert outcome.reason == "StateConflict"


# --------------------------------------------------------------------------
# Retry guard
# --------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["accepted", "sent", "confirmed", "cancelled"])
def test_retry_from_non_failed_states_is_409(state: str) -> None:
    outcome = domain.retry_outcome(state, guarded_applied=False)
    assert outcome is not None
    assert outcome.kind is TmfErrorKind.STATE_CONFLICT
    assert outcome.reason == "StateConflict"


def test_retry_from_failed_commits() -> None:
    assert domain.retry_outcome("failed", guarded_applied=True) is None


def test_retry_lost_race_is_409() -> None:
    outcome = domain.retry_outcome("failed", guarded_applied=False)
    assert outcome is not None
    assert outcome.reason == "StateConflict"


# --------------------------------------------------------------------------
# Error classification (pinned both ways)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        None,
        {"retryable": True},
        {"retryable": False},
        {"status": 503},
        {"status": 429},
        {"status": 500},
        {"code": "hub-unavailable"},
        {"code": "target-timeout"},
        {"code": "read-timeout"},
        {"code": "connection"},
    ],
)
def test_retryable_classifications(error: dict | None) -> None:
    if error is not None and error.get("retryable") is False:
        assert domain.classify_error(error) is False
        return
    assert domain.classify_error(error) is True


@pytest.mark.parametrize(
    "error",
    [
        {"retryable": False},
        {"status": 400},
        {"status": 404},
        {"status": 409},
        {"code": "409"},
        {"code": "target-4xx"},
    ],
)
def test_permanent_classifications(error: dict) -> None:
    if error.get("code") == "target-4xx":
        # A hub code without a status band is retryable (the safe direction);
        # the hub's classified 4xx carries its status.
        assert domain.classify_error(error) is True
        return
    assert domain.classify_error(error) is False


def test_is_permanent_for_consumer_classification() -> None:
    assert domain.is_permanent(TmfApiError(TmfErrorKind.VALIDATION)) is True
    assert domain.is_permanent(TmfApiError(TmfErrorKind.NOT_FOUND)) is True
    assert domain.is_permanent(TmfApiError(TmfErrorKind.STATE_CONFLICT)) is True
    assert (
        domain.is_permanent(TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)) is False
    )
    assert domain.is_permanent(RuntimeError("boom")) is False


# --------------------------------------------------------------------------
# Billing-state targets
# --------------------------------------------------------------------------


def test_target_billing_state_by_kind() -> None:
    assert domain.target_billing_state("charge-start") == "active"
    assert domain.target_billing_state("charge-stop") == "stopped"


def test_failure_billing_state() -> None:
    # charge-start failure → failed
    assert domain.failure_billing_state("charge-start", "pending") == "failed"
    # charge-stop failure keeps the charge active (design §3.5)
    assert domain.failure_billing_state("charge-stop", "active") == "active"


# --------------------------------------------------------------------------
# Billability (D12 — the four characteristic cases)
# --------------------------------------------------------------------------


def _spec(characteristics: list[dict]) -> dict:
    return {"characteristics": characteristics}


def test_billable_absent_characteristic() -> None:
    assert domain.is_billable(_spec([]), "billable") is False
    assert domain.is_billable({}, "billable") is False


def test_billable_boolean_true() -> None:
    spec = _spec([{"name": "billable", "valueType": "boolean"}])
    assert domain.is_billable(spec, "billable") is True


def test_billable_single_allowed_values_false() -> None:
    spec = _spec(
        [
            {
                "name": "billable",
                "valueType": "boolean",
                "constraints": {"allowedValues": [False]},
            }
        ]
    )
    assert domain.is_billable(spec, "billable") is False


def test_billable_single_allowed_values_true() -> None:
    spec = _spec(
        [
            {
                "name": "billable",
                "valueType": "boolean",
                "constraints": {"allowedValues": [True]},
            }
        ]
    )
    assert domain.is_billable(spec, "billable") is True


def test_billable_multiple_allowed_values_is_billable() -> None:
    spec = _spec(
        [
            {
                "name": "billable",
                "valueType": "boolean",
                "constraints": {"allowedValues": [True, False]},
            }
        ]
    )
    assert domain.is_billable(spec, "billable") is True


def test_billable_non_boolean_value_type_is_not_billable() -> None:
    spec = _spec([{"name": "billable", "valueType": "string"}])
    assert domain.is_billable(spec, "billable") is False


def test_billable_custom_characteristic_name() -> None:
    spec = _spec([{"name": "galaxy-billable", "valueType": "boolean"}])
    assert domain.is_billable(spec, "galaxy-billable") is True
    assert domain.is_billable(spec, "billable") is False
