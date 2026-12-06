"""TMF base resource and error models (TMF630 conventions, AGENTS.md §8.1).

Pydantic v2 models with alias handling for the ``@``-prefixed TMF fields
(``populate_by_name``; serialize with ``by_alias=True, exclude_none=True``).
The error model is the single place the TMF ``Error`` body is built: it has
**no field that can carry exception text**, which is what makes the contained
500 (RC-02) structurally safe.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

import psycopg
import psycopg.errors
import pydantic
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "TmfApiError",
    "TmfError",
    "TmfErrorKind",
    "TmfPolymorphicResource",
    "TmfResource",
    "map_exception",
    "tmf_error_response",
]


class _TmfModel(BaseModel):
    """Shared serialization behaviour for TMF models."""

    model_config = ConfigDict(populate_by_name=True)

    def to_tmf_dict(self) -> dict[str, Any]:
        """Serialize to the TMF JSON shape (``@``-prefixed aliases, no nulls)."""
        return self.model_dump(by_alias=True, exclude_none=True)


class TmfResource(_TmfModel):
    """TMF630 base resource: ``id``, ``href`` and ``@type`` are required."""

    id: str = Field(min_length=1)
    href: str = Field(min_length=1)
    type: str = Field(alias="@type", min_length=1)
    base_type: str | None = Field(default=None, alias="@baseType")
    schema_location: str | None = Field(default=None, alias="@schemaLocation")


class TmfPolymorphicResource(TmfResource):
    """Polymorphic TMF resource: ``@baseType`` and ``@schemaLocation`` required."""

    base_type: str = Field(alias="@baseType", min_length=1)
    schema_location: str = Field(alias="@schemaLocation", min_length=1)


class TmfErrorKind(Enum):
    """The fixed failure-kind → status mapping (never overridden)."""

    VALIDATION = 400
    AUTHENTICATION = 401
    AUTHORIZATION = 403
    NOT_FOUND = 404
    STATE_CONFLICT = 409
    DOWNSTREAM_UNAVAILABLE = 503


#: Standard reasons per status (design: tmf, standard reasons).
_STANDARD_REASONS: dict[int, str] = {
    400: "InvalidInput",
    401: "Unauthorized",
    403: "Forbidden",
    404: "NotFound",
    409: "StateConflict",
    503: "ServiceUnavailable",
    500: "InternalServerError",
}

#: boto3 error codes treated as downstream unavailability (timeout/throttling).
_THROTTLE_TIMEOUT_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "ThrottlingError",
        "RequestThrottled",
        "RequestThrottledException",
        "TooManyRequestsException",
        "SlowDown",
        "ProvisionedThroughputExceededException",
        "TimeoutException",
        "RequestTimeout",
        "RequestTimeoutException",
    }
)


class TmfError(_TmfModel):
    """The TMF ``Error`` shape.

    ``code`` and ``reason`` are required and non-empty; ``message``,
    ``status``, ``referenceError`` and ``@type`` are optional. There is no
    field that can carry exception text or stack traces.
    """

    code: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    message: str | None = None
    status: str | None = None
    referenceError: str | None = None
    type: str | None = Field(default=None, alias="@type")


class TmfApiError(Exception):
    """A mapped, TMF-shaped API error.

    ``code`` defaults to the status string and ``reason`` to the kind's
    standard reason; components may override them for domain errors (e.g.
    ``MissingIdempotencyKey``) but never the status mapping.
    """

    def __init__(
        self,
        kind: TmfErrorKind,
        *,
        code: str | None = None,
        reason: str | None = None,
        message: str | None = None,
        reference_error: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.kind = kind
        self.code = code if code is not None else str(kind.value)
        self.reason = reason if reason is not None else _STANDARD_REASONS[kind.value]
        self.message = message
        self.reference_error = reference_error
        #: Extra body members merged into the TMF ``Error`` body (e.g. a
        #: component's ``@type`` and ``errors[]``); never overrides the standard
        #: members and must not carry exception text or secrets.
        self.extra = dict(extra) if extra else None
        super().__init__(f"{self.code}: {self.reason}")


def tmf_error_response(exc: TmfApiError) -> tuple[int, dict[str, Any]]:
    """Build the ``(status, TMF Error body)`` pair for a mapped error."""
    error = TmfError(
        code=exc.code,
        reason=exc.reason,
        message=exc.message,
        referenceError=exc.reference_error,
        status=str(exc.kind.value),
    )
    body = error.to_tmf_dict()
    if exc.extra:
        body = {**exc.extra, **body}
    return exc.kind.value, body


def map_exception(exc: BaseException) -> TmfApiError | None:
    """Map a downstream failure to a :class:`TmfApiError`, or None if unmapped.

    Mapping table (design: tmf, downstream error mapping):

    - ``pydantic.ValidationError`` → VALIDATION (400)
    - ``db.OccExhaustedError`` → DOWNSTREAM_UNAVAILABLE (503)
    - psycopg ``OperationalError`` / connection loss → DOWNSTREAM_UNAVAILABLE (503)
    - psycopg ``UniqueViolation`` (SQLSTATE 23505) → STATE_CONFLICT (409),
      reason ``AlreadyProcessed`` (the natural-key backstop)
    - boto3 ``ClientError`` with timeout/throttling codes → DOWNSTREAM_UNAVAILABLE (503)
    - anything else → None (the handler factory contains it as a 500)
    """
    if isinstance(exc, pydantic.ValidationError):
        return TmfApiError(TmfErrorKind.VALIDATION)
    # Lazy import: db lands in a later task group and must not create an
    # import cycle at module load.
    from galaxy_common.db import OccExhaustedError

    if isinstance(exc, OccExhaustedError):
        return TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)
    if (
        isinstance(exc, psycopg.errors.UniqueViolation)
        or getattr(exc, "sqlstate", None) == "23505"
    ):
        return TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="AlreadyProcessed")
    if isinstance(exc, psycopg.OperationalError):
        return TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in _THROTTLE_TIMEOUT_CODES:
            return TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)
    return None
