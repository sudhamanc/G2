"""Pure domain logic for the party simulator (design §8 — tasks 7.2/7.3).

No I/O here — every function is a plain, unit-testable transformation:

- the **scenario set** (``happy``, ``stale-data``, ``down``) and the behaviour
  each drives;
- the **configuration validation** rules (``failureRate`` 0–100, non-negative
  ``latencyMs``, known scenario — invalid → TMF-shaped 400 naming the field,
  previous config retained);
- the **closed-payload key sets** (an unknown key is rejected with a 400).
"""

from __future__ import annotations

from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "BILLING_ACCOUNT_CREATE_KEYS",
    "BILLING_ACCOUNT_UPDATE_KEYS",
    "CONFIG_MUTABLE_KEYS",
    "CUSTOMER_CREATE_KEYS",
    "CUSTOMER_UPDATE_KEYS",
    "PARTY_ROLE_CREATE_KEYS",
    "PARTY_ROLE_UPDATE_KEYS",
    "SCENARIOS",
    "SCENARIO_DESCRIPTIONS",
    "reject_unknown_keys",
    "validate_config_value",
]

#: The scripted scenarios (contract › SimulatorConfig.scenario).
SCENARIOS: tuple[str, ...] = ("happy", "stale-data", "down")

#: A short description of the data API's behaviour under each scenario.
SCENARIO_DESCRIPTIONS: dict[str, str] = {
    "happy": "Serves the current (live) records.",
    "stale-data": (
        "Serves the seeded (pre-mutation) records, so the platform can "
        "demonstrate detectable staleness."
    ),
    "down": "Rejects every data call with a vendor-style error.",
}

#: The mutable config fields ``PUT /_sim/party/config`` may write (closed —
#: the resource identity fields and ``updatedAt`` are rejected).
CONFIG_MUTABLE_KEYS = frozenset({"scenario", "latencyMs", "failureRate", "seed"})

#: The closed create/update payload key sets (contract › Sim*Create /
#: Sim*Update). The ``id`` is server-generated; ``externalId`` is not mutable.
CUSTOMER_CREATE_KEYS = frozenset({"externalId", "name", "description", "status"})
CUSTOMER_UPDATE_KEYS = frozenset({"name", "description", "status"})
PARTY_ROLE_CREATE_KEYS = frozenset(
    {"externalId", "name", "role", "customerExternalId", "characteristics"}
)
PARTY_ROLE_UPDATE_KEYS = frozenset(
    {"name", "role", "customerExternalId", "characteristics"}
)
BILLING_ACCOUNT_CREATE_KEYS = frozenset(
    {"externalId", "name", "customerExternalId", "accountType", "state"}
)
BILLING_ACCOUNT_UPDATE_KEYS = frozenset(
    {"name", "customerExternalId", "accountType", "state"}
)


def reject_unknown_keys(payload: dict[str, Any], allowed: frozenset[str]) -> None:
    """Reject a key outside the closed payload's allowlist with a TMF 400
    naming the offending key (the previous config/record is retained)."""
    for key in payload:
        if key not in allowed:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Unknown field '{key}'",
            )


def validate_config_value(field: str, value: Any) -> Any:
    """Validate one config value before it is written (design §8).

    ``failureRate`` outside 0–100, a negative ``latencyMs`` or an unknown
    ``scenario`` raises a TMF-shaped 400 naming the offending field — the
    **previous configuration remains in effect** (the write is rejected before
    it is applied).
    """
    if field == "scenario":
        if value not in SCENARIOS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"scenario must be one of {', '.join(SCENARIOS)}",
            )
        return value
    if field == "latencyMs":
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="latencyMs must be a non-negative integer or null",
            )
        return value
    if field == "failureRate":
        if value is not None and (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not (0 <= value <= 100)
        ):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="failureRate must be between 0 and 100 or null",
            )
        return value
    if field == "seed":
        if not isinstance(value, str) or not (1 <= len(value) <= 64):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="seed must be a string of 1 to 64 characters",
            )
        return value
    raise TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=f"Unknown config field '{field}'",
    )
