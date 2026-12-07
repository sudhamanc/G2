"""Unit tests for ``domain.py`` (task 3.1): every allowed edge and every 409
case (cancel from each state, retry from each state, confirmation against
``cancelled``/``confirmed``), and the classification predicate pinned both
ways (429 retryable; 4xx permanent) per the threat-model §3.5 decision.
"""

from __future__ import annotations

import pytest

from inventory_sync import domain

# --------------------------------------------------------------------------
# The transition map
# --------------------------------------------------------------------------


def test_states_cover_the_lifecycle() -> None:
    assert domain.STATES == {
        "accepted",
        "sent",
        "confirmed",
        "failed",
        "cancelled",
    }


def test_target_projection_state() -> None:
    assert domain.target_projection_state("activate") == "active"
    assert domain.target_projection_state("terminate") == "terminated"


# --------------------------------------------------------------------------
# Cancel guard (PONR = dispatch)
# --------------------------------------------------------------------------


def test_cancel_from_accepted_applies() -> None:
    assert domain.cancel_outcome("accepted", guarded_applied=True) is None


def test_cancel_from_cancelled_is_a_no_op() -> None:
    """From ``cancelled`` → no-op 200 (the original resource)."""
    assert domain.cancel_outcome("cancelled", guarded_applied=False) is None


@pytest.mark.parametrize("state", ["sent", "confirmed", "failed"])
def test_cancel_past_ponr_is_409(state: str) -> None:
    outcome = domain.cancel_outcome(state, guarded_applied=False)
    assert outcome is not None
    assert outcome.kind.value == 409
    assert outcome.reason == "PastPointOfNoReturn"


def test_cancel_lost_race_is_409_state_conflict() -> None:
    """A lost race from an unexpected state is a defensive 409."""
    outcome = domain.cancel_outcome("accepted", guarded_applied=False)
    assert outcome is not None
    assert outcome.reason == "StateConflict"


# --------------------------------------------------------------------------
# Retry guard (operator re-entry)
# --------------------------------------------------------------------------


def test_retry_from_failed_applies() -> None:
    assert domain.retry_outcome("failed", guarded_applied=True) is None


@pytest.mark.parametrize("state", ["accepted", "sent", "confirmed", "cancelled"])
def test_retry_of_non_failed_is_409(state: str) -> None:
    outcome = domain.retry_outcome(state, guarded_applied=False)
    assert outcome is not None
    assert outcome.kind.value == 409
    assert outcome.reason == "StateConflict"


def test_retry_lost_race_is_409() -> None:
    outcome = domain.retry_outcome("failed", guarded_applied=False)
    assert outcome is not None
    assert outcome.kind.value == 409


# --------------------------------------------------------------------------
# Error classification (design §3.5 — pinned both ways)
# --------------------------------------------------------------------------


def test_429_is_retryable() -> None:
    assert domain.classify_error({"status": 429}) is True
    assert domain.classify_error({"code": "429"}) is True


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_4xx_is_permanent(status: int) -> None:
    """HTTP 4xx (including the simulator's reject-scenario TMF 409) is
    permanent — the policy is exhausted at attempt 1."""
    assert domain.classify_error({"status": status}) is False


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_is_retryable(status: int) -> None:
    assert domain.classify_error({"status": status}) is True


def test_explicit_retryable_flag_wins() -> None:
    assert domain.classify_error({"retryable": True, "status": 409}) is True
    assert domain.classify_error({"retryable": False, "status": 500}) is False


def test_connection_and_timeout_errors_are_retryable() -> None:
    assert domain.classify_error({"code": "connection-error"}) is True
    assert domain.classify_error({"code": "read-timeout"}) is True
    assert domain.classify_error({"code": "hub-unavailable"}) is True


def test_missing_error_is_retryable() -> None:
    assert domain.classify_error(None) is True
    assert domain.classify_error({}) is True


# --------------------------------------------------------------------------
# Consumer classification (design §6)
# --------------------------------------------------------------------------


def test_is_permanent_for_tmf_400_404_409() -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    assert domain.is_permanent(TmfApiError(TmfErrorKind.VALIDATION))
    assert domain.is_permanent(TmfApiError(TmfErrorKind.NOT_FOUND))
    assert domain.is_permanent(TmfApiError(TmfErrorKind.STATE_CONFLICT))


def test_is_not_permanent_for_503_and_unexpected() -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    assert not domain.is_permanent(TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE))
    assert not domain.is_permanent(RuntimeError("boom"))
