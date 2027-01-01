"""Typed envelopes, error vocabulary and correlation ids (task 3.3).

Design › Runtime HTTP contract, design › Error model, design › Confirmation
protocol (response envelope blocks); threat-model T-2 / D-7 / I-7.

* ``RequestEnvelope`` — ``POST /invocations`` body, Pydantic v2 with
  ``extra="forbid"``: ``message`` required, non-empty and at most 8,000
  characters; optional ``sessionId``; optional ``confirm {id, approve}`` with a
  strict boolean ``approve`` — the only field that can set a confirmation.
* ``ResponseEnvelope`` — the 200 envelope with ``status`` in
  ``ok``/``confirmation_required``/``refused``/``configuration_error``; the
  ``confirmation`` and ``refusal`` blocks serialise as JSON ``null`` when not
  applicable, and the status/block pairing is enforced (a
  ``confirmation_required`` turn carries a confirmation block, a ``refused``
  turn a refusal block, nothing else does).
* The exact configuration-error codes and refusal reasons of the error model,
  plus the tool-error vocabulary pinned to ``gateway_client``'s.
* The correlation-id pattern ``^[A-Za-z0-9._:-]{1,128}$`` with a fresh UUIDv4
  when the header is absent or malformed.
* The HTTP error bodies: ``{"error": {"code": ..., "message"?: ...}}``, the
  ``configuration_error`` 500 body, and the ``"<component>: <category>"`` tool
  error shape. No body echoes request values, addresses, tokens or stack
  traces.
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

__all__ = [
    "CONFIGURATION_ERROR_CODES",
    "CORRELATION_ID_MAX_LENGTH",
    "CORRELATION_ID_PATTERN",
    "CORRELATION_ID_RE",
    "MAX_MESSAGE_CHARS",
    "MAX_REASON_CHARS",
    "REFUSAL_REASONS",
    "TOOL_ERROR_CATEGORIES",
    "TURN_STATUSES",
    "ConfigurationErrorBody",
    "ConfigurationErrorCode",
    "ConfigurationErrorDetail",
    "ConfirmChoice",
    "ConfirmationBlock",
    "ErrorObject",
    "ErrorResponse",
    "RefusalBlock",
    "RefusalReason",
    "RequestEnvelope",
    "ResponseEnvelope",
    "ToolErrorCategory",
    "ToolErrorData",
    "ToolErrorEnvelope",
    "TurnStatus",
    "error_body",
    "resolve_correlation_id",
    "validate_correlation_id",
]

#: ``message`` bound (design › Runtime HTTP contract; threat-model D-7).
MAX_MESSAGE_CHARS: Final[int] = 8000

#: Component TMF ``reason``/``message`` carried on a tool error is trimmed to
#: this many printable characters (design › Error model).
MAX_REASON_CHARS: Final[int] = 300

#: Correlation-id header pattern (design › Runtime HTTP contract).
CORRELATION_ID_PATTERN: Final[str] = r"^[A-Za-z0-9._:-]{1,128}$"
CORRELATION_ID_MAX_LENGTH: Final[int] = 128
CORRELATION_ID_RE: Final[re.Pattern[str]] = re.compile(CORRELATION_ID_PATTERN)

TurnStatus = Literal["ok", "confirmation_required", "refused", "configuration_error"]
TURN_STATUSES: Final[frozenset[str]] = frozenset(
    {"ok", "confirmation_required", "refused", "configuration_error"}
)

RefusalReason = Literal[
    "permission_denied",
    "permission_unavailable",
    "confirmation_missing",
    "no_acting_user",
    "component_error",
]
REFUSAL_REASONS: Final[frozenset[str]] = frozenset(
    {
        "permission_denied",
        "permission_unavailable",
        "confirmation_missing",
        "no_acting_user",
        "component_error",
    }
)

ConfigurationErrorCode = Literal[
    "AgentNotBound",
    "ProfileNotFound",
    "ProfileDeactivated",
    "SecretReferenceMissing",
    "SecretStoreUnavailable",
    "RegistryUnavailable",
    "RegistryUnauthorized",
    "FallbackProfileUnresolvable",
    "ModelProviderConfigError",
    "ModelProviderUnavailable",
    "AuthConfigurationInvalid",
    "GatewayUnauthorized",
    "GatewayUnavailable",
    "InternalError",
]
CONFIGURATION_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "AgentNotBound",
        "ProfileNotFound",
        "ProfileDeactivated",
        "SecretReferenceMissing",
        "SecretStoreUnavailable",
        "RegistryUnavailable",
        "RegistryUnauthorized",
        "FallbackProfileUnresolvable",
        "ModelProviderConfigError",
        "ModelProviderUnavailable",
        "AuthConfigurationInvalid",
        "GatewayUnauthorized",
        "GatewayUnavailable",
        "InternalError",
    }
)

#: The typed tool-error vocabulary (matches ``gateway_client``): the eight
#: component categories produced by the response interceptor plus the gateway/
#: guard's own ``unknown_tool``, ``no_acting_user`` and ``invalid_request``.
ToolErrorCategory = Literal[
    "validation_error",
    "unauthenticated",
    "authorization_denied",
    "not_found",
    "state_conflict",
    "unavailable",
    "timeout",
    "internal",
    "unknown_tool",
    "no_acting_user",
    "invalid_request",
]
TOOL_ERROR_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "validation_error",
        "unauthenticated",
        "authorization_denied",
        "not_found",
        "state_conflict",
        "unavailable",
        "timeout",
        "internal",
        "unknown_tool",
        "no_acting_user",
        "invalid_request",
    }
)


def validate_correlation_id(value: str | None) -> str | None:
    """Return ``value`` when it matches the correlation-id pattern, else ``None``.

    ``None``, a non-string or a malformed value yields ``None`` so the caller
    generates a fresh UUIDv4.
    """
    if isinstance(value, str) and CORRELATION_ID_RE.fullmatch(value):
        return value
    return None


def resolve_correlation_id(value: str | None) -> str:
    """The validated ``X-Correlation-Id`` header value or a fresh UUIDv4.

    A fresh UUIDv4 is generated when the header is absent or malformed (design
    › Runtime HTTP contract); it is echoed on every response.
    """
    validated = validate_correlation_id(value)
    if validated is not None:
        return validated
    return str(uuid.uuid4())


def error_body(code: str, message: str | None = None) -> dict[str, Any]:
    """The HTTP error body ``{"error": {"code": ...}}`` (``message`` when given).

    Never echoes request values: the caller passes a fixed code and, when one
    is appropriate, a fixed message.
    """
    error: dict[str, Any] = {"code": code}
    if message is not None:
        error["message"] = message
    return {"error": error}


class ConfirmChoice(BaseModel):
    """The request envelope's ``confirm`` block: opaque id plus approve flag.

    ``approve`` is a strict boolean: only JSON ``true`` approves a proposal.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    approve: StrictBool


class RequestEnvelope(BaseModel):
    """The ``POST /invocations`` request body (design › Runtime HTTP contract)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    sessionId: str | None = Field(default=None, min_length=1)
    confirm: ConfirmChoice | None = None

    @field_validator("message")
    @classmethod
    def _message_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank")
        return value


class ConfirmationBlock(BaseModel):
    """The deterministic ``confirmation`` block of a ``confirmation_required`` turn."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    tool: str = Field(min_length=1)
    arguments: dict[str, Any]
    expiresAt: str = Field(min_length=1)


class RefusalBlock(BaseModel):
    """The ``refusal`` block of a ``refused`` turn: tool and fixed reason."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str = Field(min_length=1)
    reason: RefusalReason


class ResponseEnvelope(BaseModel):
    """The response envelope of one runtime turn (design › Runtime HTTP contract).

    ``profile`` is the resolved profile name (``None`` on a configuration
    error before resolution); ``answer`` is the model's text (``None`` when not
    applicable); ``confirmation`` and ``refusal`` serialise as ``null`` when not
    applicable. A ``confirmation_required`` turn carries a confirmation block, a
    ``refused`` turn a refusal block, and no other status carries either.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    agent: str = Field(min_length=1)
    sessionId: str = Field(min_length=1)
    correlationId: str
    status: TurnStatus
    profile: str | None = None
    answer: str | None = None
    confirmation: ConfirmationBlock | None = None
    refusal: RefusalBlock | None = None

    @field_validator("correlationId")
    @classmethod
    def _correlation_id_must_match_pattern(cls, value: str) -> str:
        if not CORRELATION_ID_RE.fullmatch(value):
            raise ValueError("correlationId must match ^[A-Za-z0-9._:-]{1,128}$")
        return value

    @model_validator(mode="after")
    def _blocks_must_match_status(self) -> ResponseEnvelope:
        if self.status != "confirmation_required" and self.confirmation is not None:
            raise ValueError(
                "a confirmation block is only valid for status confirmation_required"
            )
        if self.status != "refused" and self.refusal is not None:
            raise ValueError("a refusal block is only valid for status refused")
        if self.status == "confirmation_required" and self.confirmation is None:
            raise ValueError(
                "status confirmation_required requires a confirmation block"
            )
        if self.status == "refused" and self.refusal is None:
            raise ValueError("status refused requires a refusal block")
        return self

    def to_body(self) -> dict[str, Any]:
        """The JSON-serialisable envelope body (blocks ``null`` when not applicable)."""
        return self.model_dump(mode="json")


class ErrorObject(BaseModel):
    """One error body's ``error`` object: fixed ``code`` and optional message."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    message: str | None = None


class ErrorResponse(BaseModel):
    """A non-envelope HTTP error body: ``{"error": {...}}`` (400/401)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error: ErrorObject


class ConfigurationErrorDetail(BaseModel):
    """The 500 ``configuration_error`` detail: a named code and a bounded message."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: ConfigurationErrorCode
    message: str = Field(min_length=1)


class ConfigurationErrorBody(BaseModel):
    """The HTTP 500 ``configuration_error`` body (design › Error model).

    The message names the agent/profile and, for secret failures, only the
    secret reference identifier — never a credential value, provider URL or
    stack trace.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["configuration_error"] = "configuration_error"
    error: ConfigurationErrorDetail


class ToolErrorData(BaseModel):
    """The typed ``data`` of a normalised tool error (design › Error model)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    component: str = Field(min_length=1)
    category: ToolErrorCategory
    reason: str | None = Field(default=None, min_length=1, max_length=MAX_REASON_CHARS)
    field: str | None = Field(default=None, min_length=1, max_length=MAX_REASON_CHARS)


class ToolErrorEnvelope(BaseModel):
    """The typed tool error returned to the model: ``message`` + ``data``.

    ``message`` is always ``"<component>: <category>"`` and ``data`` carries
    the fixed vocabulary; addresses, ARNs, stack traces, response bodies and
    other callers' data never appear.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    message: str = Field(min_length=1)
    data: ToolErrorData

    @model_validator(mode="after")
    def _message_must_be_component_and_category(self) -> ToolErrorEnvelope:
        expected = f"{self.data.component}: {self.data.category}"
        if self.message != expected:
            raise ValueError("tool error message must be '<component>: <category>'")
        return self
