"""Pure domain models and the error-classification predicate (design §3.5, §9).

The retryable/non-retryable table (``connection-error``,
``target-timeout``, ``target-429``, ``target-5xx``, ``rate-limited``,
``mapping-timeout``, ``mapping-error``, ``hub-unavailable`` →
retryable; ``target-4xx``, ``target-redirect``, ``unknown-system``,
``unknown-operation``, ``ssrf-blocked``, ``mapping-not-active``,
``duplicate-external-ref``, ``missing-path-param`` → non-retryable) and the
``ConnectorResult``/``ConnectorError`` envelope models mirroring the
contract's seam schemas (business outcomes are ``200`` envelopes on the
seam, TMF ``Error`` on management).

Pure module — no I/O, no AWS: the transports and the invoke pipeline
classify here, and the seam handlers serialize the envelopes.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ConnectorError",
    "ConnectorResult",
    "ErrorCode",
    "classify_http_status",
    "failed",
]


class ErrorCode(str, Enum):
    """The stable machine codes of the §3.5 classification table."""

    CONNECTION_ERROR = "connection-error"
    TARGET_TIMEOUT = "target-timeout"
    TARGET_429 = "target-429"
    TARGET_5XX = "target-5xx"
    RATE_LIMITED = "rate-limited"
    MAPPING_TIMEOUT = "mapping-timeout"
    MAPPING_ERROR = "mapping-error"
    HUB_UNAVAILABLE = "hub-unavailable"
    TARGET_4XX = "target-4xx"
    TARGET_REDIRECT = "target-redirect"
    UNKNOWN_SYSTEM = "unknown-system"
    UNKNOWN_OPERATION = "unknown-operation"
    SSRF_BLOCKED = "ssrf-blocked"
    MAPPING_NOT_ACTIVE = "mapping-not-active"
    DUPLICATE_EXTERNAL_REF = "duplicate-external-ref"
    #: ADR-0018: an operation's ``pathParams`` placeholder resolved to a
    #: missing/empty payload value — the invoke fails without calling the
    #: target (non-retryable; not in :data:`RETRYABLE_CODES`).
    MISSING_PATH_PARAM = "missing-path-param"


#: The retryable half of the §3.5 table (every other code is non-retryable).
RETRYABLE_CODES: frozenset[str] = frozenset(
    {
        ErrorCode.CONNECTION_ERROR.value,
        ErrorCode.TARGET_TIMEOUT.value,
        ErrorCode.TARGET_429.value,
        ErrorCode.TARGET_5XX.value,
        ErrorCode.RATE_LIMITED.value,
        ErrorCode.MAPPING_TIMEOUT.value,
        ErrorCode.MAPPING_ERROR.value,
        ErrorCode.HUB_UNAVAILABLE.value,
    }
)


def is_retryable(code: str) -> bool:
    """The §3.5 predicate: True for the retryable codes, False otherwise."""
    return code in RETRYABLE_CODES


class ConnectorError(BaseModel):
    """The classified failure (contract › ConnectorError).

    ``message`` is human-readable detail and must never carry secrets or
    payload content (the hub's logging rules apply to every error surface).
    """

    model_config = ConfigDict(populate_by_name=True)

    retryable: bool
    code: str = Field(min_length=1)
    message: str = Field(min_length=1)

    def to_dict(self) -> dict[str, Any]:
        """The seam wire shape (camelCase-free: the contract's own names)."""
        return {"retryable": self.retryable, "code": self.code, "message": self.message}


class ConnectorResult(BaseModel):
    """The invoke result envelope (contract › InvokeResult / PollResult).

    Every business outcome — ``completed``, ``accepted``, ``failed`` — is a
    ``200`` body on the seam (D4): ``failed`` is a normal result carrying
    the classified :class:`ConnectorError`, never an HTTP error.
    ``confirmedAt`` is the poll outcome's confirmation timestamp.
    """

    model_config = ConfigDict(populate_by_name=True)

    status: str  # completed | accepted | failed | confirmed | pending
    external_ref: str | None = Field(default=None, alias="externalRef")
    data: dict[str, Any] | None = None
    error: ConnectorError | None = None
    confirmed_at: str | None = Field(default=None, alias="confirmedAt")

    def to_envelope(self) -> dict[str, Any]:
        """The seam wire shape (contract › InvokeResult / PollResult names)."""
        body: dict[str, Any] = {"status": self.status}
        if self.external_ref is not None:
            body["externalRef"] = self.external_ref
        if self.data is not None:
            body["data"] = self.data
        if self.confirmed_at is not None:
            body["confirmedAt"] = self.confirmed_at
        if self.error is not None:
            body["error"] = self.error.to_dict()
        return body


def failed(code: ErrorCode | str, message: str) -> ConnectorResult:
    """Build a ``failed`` envelope from a code (the retryability is the
    §3.5 predicate — never a caller-supplied flag)."""
    code_value = code.value if isinstance(code, ErrorCode) else code
    return ConnectorResult(
        status="failed",
        error=ConnectorError(
            retryable=is_retryable(code_value), code=code_value, message=message
        ),
    )


def classify_http_status(status: int, *, detail: str = "") -> ConnectorResult:
    """Classify a target HTTP status (the §3.5 rows).

    2xx is **not** handled here (the caller maps the response body); 429 →
    ``target-429`` (retryable), 5xx → ``target-5xx`` (retryable), 3xx →
    ``target-redirect`` (non-retryable — redirects are never followed),
    4xx → ``target-4xx`` (non-retryable).
    """
    if 200 <= status < 300:
        raise ValueError("classify_http_status handles non-2xx statuses only")
    if status == 429:
        return failed(ErrorCode.TARGET_429, detail or "target responded 429")
    if 500 <= status < 600:
        return failed(ErrorCode.TARGET_5XX, detail or f"target responded {status}")
    if 300 <= status < 400:
        return failed(
            ErrorCode.TARGET_REDIRECT,
            detail or f"target responded {status} (redirects are not followed)",
        )
    return failed(ErrorCode.TARGET_4XX, detail or f"target responded {status}")
