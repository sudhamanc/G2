"""The error model (design §17 — task 4.2).

**Vendor surface (data API):** ``{error: {code, reason}}``, deliberately not
TMF-shaped (the hub's response mapping translates):

| Code                     | HTTP | Meaning                                        |
|--------------------------|------|------------------------------------------------|
| ``INVALID_REQUEST``      | 400  | validation — names the offending field         |
| ``UNAUTHORIZED``         | 401  | missing/wrong ``X-Api-Key``                    |
| ``NOT_FOUND``            | 404  | unknown work reference                         |
| ``STATE_CONFLICT``       | 409  | cancelling settled work — names the state      |
| ``TEMPORARILY_UNAVAILABLE`` | 503 | retryable: fail-first sighting, failure-rate   |
| ``FULFILLMENT_FAILED`` / ``PROVISIONING_FAILED`` | — | NOT an API response — the in-flight failure carried on the work resource |

**Control surface:** the TMF ``Error`` schema via
:class:`galaxy_common.tmf.TmfApiError` (400 InvalidInput / 401 / 403 / 404 /
500; 409 deliberately unused on the control plane).

Every error carries the ``X-Correlation-Id`` echo (the handler factory's
job) and a Powertools log line with ``correlation_id`` — never secret
values.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "VENDOR_ERROR_STATUS",
    "VendorApiError",
    "vendor_error_response",
]

#: The vendor error code → HTTP status map (design §17). ``FULFILLMENT_FAILED``
#: / ``PROVISIONING_FAILED`` are **not** API responses — they ride the work
#: resource's ``error`` member.
VENDOR_ERROR_STATUS: dict[str, int] = {
    "INVALID_REQUEST": 400,
    "UNAUTHORIZED": 401,
    "NOT_FOUND": 404,
    "STATE_CONFLICT": 409,
    "TEMPORARILY_UNAVAILABLE": 503,
}


class VendorApiError(Exception):
    """A mapped, vendor-shaped API error (the data surface only).

    ``code`` must be one of :data:`VENDOR_ERROR_STATUS`; ``reason`` is
    non-empty and names the offending field where applicable.
    """

    def __init__(self, code: str, reason: str) -> None:
        if code not in VENDOR_ERROR_STATUS:
            raise ValueError(f"unknown vendor error code: {code}")
        if not reason:
            raise ValueError("vendor error reason must be non-empty")
        self.code = code
        self.reason = reason
        super().__init__(f"{code}: {reason}")

    @property
    def status(self) -> int:
        return VENDOR_ERROR_STATUS[self.code]

    @classmethod
    def invalid_request(cls, reason: str) -> VendorApiError:
        return cls("INVALID_REQUEST", reason)

    @classmethod
    def unauthorized(
        cls, reason: str = "A valid X-Api-Key is required"
    ) -> VendorApiError:
        return cls("UNAUTHORIZED", reason)

    @classmethod
    def not_found(cls, reason: str) -> VendorApiError:
        return cls("NOT_FOUND", reason)

    @classmethod
    def state_conflict(cls, reason: str) -> VendorApiError:
        return cls("STATE_CONFLICT", reason)

    @classmethod
    def unavailable(
        cls, reason: str = "Work acceptance temporarily unavailable — retry"
    ) -> VendorApiError:
        return cls("TEMPORARILY_UNAVAILABLE", reason)


def vendor_error_response(exc: VendorApiError) -> tuple[int, dict[str, Any]]:
    """Build the ``(status, {error: {code, reason}})`` pair."""
    return exc.status, {"error": {"code": exc.code, "reason": exc.reason}}
