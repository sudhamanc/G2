"""Task 3.4 — config validation bounds and merge semantics (design §8)."""

from __future__ import annotations

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from fulfillment_core.config import validate_config_update

# The guard's own tests cover the ranges; here the seam only needs to
# pass/fail deterministically.


def _allow_all(url: str) -> None:
    return None


def _reject(url: str) -> None:
    raise TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message="callbackUrl rejected by the guard",
    )


def test_valid_full_update() -> None:
    validated = validate_config_update(
        {
            "scenario": "late-callback",
            "seed": "demo-seed-2",
            "latencyMs": 100,
            "failureRate": 25.5,
            "callbackDelayMs": 7_200_000,
            "callbackUrl": "https://hub.example.com/callbacks/cosmos",
            "timeoutHoldMs": 20000,
        },
        url_validator=_allow_all,
    )
    assert validated["scenario"] == "late-callback"
    assert validated["callbackDelayMs"] == 7_200_000  # unbounded (ADR-0021)
    assert validated["callbackUrl"] == "https://hub.example.com/callbacks/cosmos"


@pytest.mark.parametrize(
    "body",
    [
        {"failureRate": 150},
        {"failureRate": -1},
        {"latencyMs": -1},
        {"latencyMs": 25001},
        {"timeoutHoldMs": -1},
        {"timeoutHoldMs": 25001},
        {"callbackDelayMs": -1},
        {"scenario": "nope"},
        {"seed": ""},
        {"seed": "x" * 65},
        {"workCounter": 5},  # read-only counters are unknown keys
        {"callCounter": 5},
        {"bogus": 1},
    ],
)
def test_invalid_bodies_rejected(body: dict[str, object]) -> None:
    with pytest.raises(TmfApiError):
        validate_config_update(body, url_validator=_allow_all)


def test_unguarded_callback_url_rejected() -> None:
    with pytest.raises(TmfApiError):
        validate_config_update(
            {"callbackUrl": "https://169.254.169.254/latest"}, url_validator=_reject
        )


def test_callback_url_null_clears() -> None:
    validated = validate_config_update({"callbackUrl": None}, url_validator=_allow_all)
    assert validated["callbackUrl"] is None


def test_merge_semantics_only_validated_keys() -> None:
    # A scenario switch never resets callbackUrl — the update carries exactly
    # the provided fields.
    validated = validate_config_update(
        {"scenario": "timeout"}, url_validator=_allow_all
    )
    assert set(validated) == {"scenario"}


def test_subnormal_failure_rate_normalized_to_zero() -> None:
    """A schema-valid ``failureRate`` below ~1e-128 is normalized to 0.0 —
    DynamoDB's boto3 serializer traps ``Underflow`` below decimal exponent
    -128, so storing it verbatim would 500 a valid body. The overlay behaves
    identically at 0 (``failure_rate_hit`` never fires at 0)."""
    validated = validate_config_update(
        {"failureRate": 7.30348036760485e-173}, url_validator=_allow_all
    )
    assert validated["failureRate"] == 0.0
    # The smallest representable magnitude (exponent exactly -128) is kept.
    validated = validate_config_update(
        {"failureRate": 5e-128}, url_validator=_allow_all
    )
    assert validated["failureRate"] == 5e-128
    # Ordinary rates are untouched.
    validated = validate_config_update({"failureRate": 25.5}, url_validator=_allow_all)
    assert validated["failureRate"] == 25.5


def test_all_or_nothing_first_violation_wins() -> None:
    # The first violation raises; nothing is persisted (the caller applies
    # nothing — the previous configuration remains in effect).
    with pytest.raises(TmfApiError):
        validate_config_update(
            {"scenario": "happy-path", "failureRate": 150}, url_validator=_allow_all
        )
