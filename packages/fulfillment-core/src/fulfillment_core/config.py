"""Config validation bounds and merge-update semantics (design §8 — task 3.4).

**Validation bounds (pinned — the contract enforces the same via schema
``minimum``/``maximum``/``enum``):**

| Field            | Bound                                   |
|------------------|-----------------------------------------|
| ``scenario``     | enum of the six                         |
| ``seed``         | string, 1–64 chars                      |
| ``latencyMs``    | integer 0–25 000                        |
| ``failureRate``  | number 0–100 (a sub-1e-128 rate is normalized to 0 — DynamoDB's serializer traps ``Underflow`` below exponent -128) |
| ``callbackDelayMs`` | integer ≥ 0, **no upper bound** (ADR-0021) |
| ``callbackUrl``  | uri-or-null, url-guarded                |
| ``timeoutHoldMs``| integer 0–25 000                        |
| ``workCounter``/``callCounter`` | read-only (closed body → 400 if sent) |

**Merge semantics (NRM precedent):** validate **all** provided fields
first, then a single ``UpdateItem`` applying exactly the validated set —
atomic, all-or-nothing: an invalid body is a TMF 400 and the **previous
configuration remains in effect** in its entirety. The body is **closed**:
an unknown key — including the read-only counters — is a 400.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

from fulfillment_core.plan import SCENARIO_NAMES

__all__ = [
    "CONFIG_MUTABLE_KEYS",
    "CONFIG_READ_ONLY_KEYS",
    "validate_config_update",
]

#: The mutable config fields (the closed update body's allow-list).
CONFIG_MUTABLE_KEYS: frozenset[str] = frozenset(
    {
        "scenario",
        "seed",
        "latencyMs",
        "failureRate",
        "callbackDelayMs",
        "callbackUrl",
        "timeoutHoldMs",
    }
)

#: The read-only fields (present on reads; a 400 when sent on a write).
CONFIG_READ_ONLY_KEYS: frozenset[str] = frozenset({"workCounter", "callCounter"})

#: The injectable URL-guard seam (the real one lives in ``url_guard``).
UrlValidator = Callable[[str], None]

#: The smallest decimal exponent the DynamoDB boto3 serializer accepts
#: (``DYNAMODB_CONTEXT`` has ``Emin=-128`` and traps ``Underflow``). A
#: ``failureRate`` below ~1e-128 is functionally 0 for the percentage
#: overlay (``failure_rate_hit`` never fires at 0), but storing it verbatim
#: would raise ``decimal.Underflow`` inside boto3 — a 500 on a
#: schema-valid body. The engine therefore normalizes such values to 0.0,
#: the value the overlay behaves as anyway (discovered by the contract
#: suite's generated cases once the ST108 exclusion was dropped).
_DDB_MIN_RATE_EXPONENT = -128


def _ddb_safe_rate(rate: float) -> float:
    """Normalize a ``failureRate`` to a DynamoDB-serializable value: a
    nonzero rate whose decimal exponent is below :data:`_DDB_MIN_RATE_EXPONENT`
    becomes ``0.0`` (functionally identical for the overlay)."""
    if rate == 0.0:
        return 0.0
    # The exponent of a finite Decimal is an int (NaN/Infinity carry the
    # sentinels 'n'/'F' — unreachable here: the range check above rejects
    # them before this runs).
    exponent = Decimal(str(rate)).as_tuple().exponent
    if isinstance(exponent, int) and exponent < _DDB_MIN_RATE_EXPONENT:
        return 0.0
    return rate


def _validation_error(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def validate_config_update(
    body: Mapping[str, Any],
    *,
    url_validator: UrlValidator | None = None,
) -> dict[str, Any]:
    """Validate a closed ``PUT /config`` body; return exactly the validated
    set (the merge payload). Raises ``TmfApiError`` (400 InvalidInput) on
    the first violation — the caller persists **nothing** (all-or-nothing;
    the previous configuration remains in effect)."""
    if not isinstance(body, Mapping):
        raise _validation_error("a JSON object body is required")
    unknown = set(body) - CONFIG_MUTABLE_KEYS
    if unknown:
        names = ", ".join(sorted(unknown))
        raise _validation_error(f"unknown configuration key(s): {names}")
    validated: dict[str, Any] = {}

    if "scenario" in body:
        scenario = body["scenario"]
        if not isinstance(scenario, str) or scenario not in SCENARIO_NAMES:
            raise _validation_error(
                f"scenario must be one of: {', '.join(SCENARIO_NAMES)}"
            )
        validated["scenario"] = scenario

    if "seed" in body:
        seed = body["seed"]
        if not isinstance(seed, str) or not (1 <= len(seed) <= 64):
            raise _validation_error("seed must be a string of 1–64 characters")
        validated["seed"] = seed

    if "latencyMs" in body:
        latency = body["latencyMs"]
        if (
            not isinstance(latency, int)
            or isinstance(latency, bool)
            or not (0 <= latency <= 25000)
        ):
            raise _validation_error("latencyMs must be an integer between 0 and 25000")
        validated["latencyMs"] = latency

    if "failureRate" in body:
        rate = body["failureRate"]
        if (
            isinstance(rate, bool)
            or not isinstance(rate, (int, float))
            or not (0 <= rate <= 100)
        ):
            raise _validation_error("failureRate must be between 0 and 100")
        validated["failureRate"] = _ddb_safe_rate(float(rate))

    if "callbackDelayMs" in body:
        delay = body["callbackDelayMs"]
        if not isinstance(delay, int) or isinstance(delay, bool) or delay < 0:
            raise _validation_error("callbackDelayMs must be an integer >= 0")
        validated["callbackDelayMs"] = delay

    if "timeoutHoldMs" in body:
        hold = body["timeoutHoldMs"]
        if (
            not isinstance(hold, int)
            or isinstance(hold, bool)
            or not (0 <= hold <= 25000)
        ):
            raise _validation_error(
                "timeoutHoldMs must be an integer between 0 and 25000"
            )
        validated["timeoutHoldMs"] = hold

    if "callbackUrl" in body:
        url = body["callbackUrl"]
        if url is not None:
            if not isinstance(url, str) or not url:
                raise _validation_error("callbackUrl must be a URL or null")
            if url_validator is None:
                # Lazy import: url_guard lands in task 4.1; the seam keeps
                # config.py importable before it.
                from fulfillment_core.url_guard import validate_callback_url

                url_validator = validate_callback_url
            url_validator(url)  # raises TmfApiError (400) when unguarded
        validated["callbackUrl"] = url  # null clears

    return validated
