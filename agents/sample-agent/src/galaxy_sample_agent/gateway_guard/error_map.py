"""Component HTTP status → normalized tool-error vocabulary.

Design › Error model › Tool error categories: the response interceptor turns a
target failure into a JSON-RPC tool error whose message is always
``"<component>: <category>"`` and whose ``data`` is built from the fixed
vocabulary ``{component, category, reason?, field?}``. Addresses, ARN strings,
exception text, stack traces, response bodies and other callers' data are
dropped; the component TMF ``reason``/``message`` is trimmed to at most 300
printable characters and only ``reason`` (on the validated statuses) and the
invalid ``field`` (on validation errors) are carried.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

__all__ = [
    "AUTHORIZATION_DENIED",
    "CATEGORY_BY_STATUS",
    "INTERNAL",
    "INVALID_REQUEST_CODE",
    "MAX_REASON_CHARS",
    "NOT_FOUND",
    "STATE_CONFLICT",
    "TIMEOUT",
    "TOOL_ERROR_CODE",
    "UNAUTHENTICATED",
    "UNAVAILABLE",
    "VALIDATION_ERROR",
    "ToolError",
    "category_for_status",
    "category_for_transport_error",
    "extract_field",
    "normalize_tool_error",
    "sanitize_text",
]

#: Component TMF reason/message is trimmed to this many printable characters.
MAX_REASON_CHARS: Final = 300

#: JSON-RPC error codes the guard uses.
TOOL_ERROR_CODE: Final = -32000
INVALID_REQUEST_CODE: Final = -32600

VALIDATION_ERROR: Final = "validation_error"
UNAUTHENTICATED: Final = "unauthenticated"
AUTHORIZATION_DENIED: Final = "authorization_denied"
NOT_FOUND: Final = "not_found"
STATE_CONFLICT: Final = "state_conflict"
UNAVAILABLE: Final = "unavailable"
TIMEOUT: Final = "timeout"
INTERNAL: Final = "internal"

#: HTTP status → category (design › Error model table).
CATEGORY_BY_STATUS: Final[dict[int, str]] = {
    400: VALIDATION_ERROR,
    401: UNAUTHENTICATED,
    403: AUTHORIZATION_DENIED,
    404: NOT_FOUND,
    409: STATE_CONFLICT,
    500: INTERNAL,
    502: INTERNAL,
    503: UNAVAILABLE,
    504: TIMEOUT,
}

#: Categories that carry the component's TMF ``reason``.
REASON_CATEGORIES: Final[frozenset[str]] = frozenset(
    {VALIDATION_ERROR, AUTHORIZATION_DENIED, NOT_FOUND, STATE_CONFLICT}
)

#: Fragments that must never survive in a carried reason (internal detail).
_FORBIDDEN_REASON_FRAGMENTS: Final[tuple[str, ...]] = (
    "arn:",
    "://",
    "traceback",
    "bearer",
)

#: Error messages the delivered components use to name the offending field.
_FIELD_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"invalid value for ['\"]([^'\"]+)['\"]", re.IGNORECASE),
    re.compile(r"unknown field ['\"]([^'\"]+)['\"]", re.IGNORECASE),
    re.compile(r"field ['\"]([^'\"]+)['\"]", re.IGNORECASE),
    re.compile(r"attribute ['\"]([^'\"]+)['\"]", re.IGNORECASE),
    re.compile(
        r"^([A-Za-z_][A-Za-z0-9_.-]*)\s+(?:filter|must be|is required)",
        re.IGNORECASE,
    ),
)

#: A field identifier safe to echo back to the model.
_FIELD_SAFE_RE: Final = re.compile(r"^[A-Za-z0-9_.\-\[\]]{1,300}$")


def sanitize_text(value: Any, *, max_chars: int = MAX_REASON_CHARS) -> str | None:
    """Trim to printable characters, collapse whitespace, cap at ``max_chars``."""
    if not isinstance(value, str):
        return None
    printable = "".join(ch for ch in value if ch.isprintable())
    collapsed = " ".join(printable.split())
    if not collapsed:
        return None
    trimmed = collapsed[:max_chars].rstrip()
    return trimmed or None


def extract_field(message: Any) -> str | None:
    """The invalid field named in a component validation message, if any."""
    text = sanitize_text(message)
    if text is None:
        return None
    for pattern in _FIELD_PATTERNS:
        match = pattern.search(text)
        if match:
            candidate = match.group(1).strip()
            if _FIELD_SAFE_RE.fullmatch(candidate):
                return candidate
            return None
    return None


def _coerce_body(body: Any) -> Any:
    if isinstance(body, str):
        try:
            return json.loads(body)
        except (ValueError, TypeError):
            return None
    return body


def _tmf_error_mapping(body: Any) -> Mapping[str, Any]:
    """The mapping carrying the component's TMF Error fields, when present."""
    payload = _coerce_body(body)
    if not isinstance(payload, Mapping):
        return {}
    error = payload.get("error")
    if "result" not in payload and isinstance(error, Mapping):
        data = error.get("data")
        if isinstance(data, Mapping) and any(
            key in data for key in ("reason", "message", "field", "code")
        ):
            return data
        return error
    if any(key in payload for key in ("reason", "message", "field", "code")):
        return payload
    return {}


def _extract_reason(mapping: Mapping[str, Any]) -> str | None:
    reason = sanitize_text(mapping.get("reason"))
    if reason is None:
        return None
    lower = reason.lower()
    if any(fragment in lower for fragment in _FORBIDDEN_REASON_FRAGMENTS):
        return None
    return reason


def _extract_mapping_field(mapping: Mapping[str, Any]) -> str | None:
    explicit = sanitize_text(mapping.get("field"))
    if explicit is not None and _FIELD_SAFE_RE.fullmatch(explicit):
        return explicit
    return extract_field(mapping.get("message"))


def category_for_status(status: int | None) -> str:
    """Category for a component HTTP status (any unknown status → internal)."""
    if status is None:
        return INTERNAL
    return CATEGORY_BY_STATUS.get(status, INTERNAL)


def category_for_transport_error(error: BaseException) -> str:
    """Category for a connection/timeout failure (design › Error model table)."""
    if isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower():
        return TIMEOUT
    return UNAVAILABLE


@dataclass(frozen=True)
class ToolError:
    """A normalized component tool error from the fixed vocabulary."""

    component: str
    category: str
    reason: str | None = None
    field: str | None = None

    @property
    def message(self) -> str:
        return f"{self.component}: {self.category}"

    def data(self) -> dict[str, str]:
        payload: dict[str, str] = {
            "component": self.component,
            "category": self.category,
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        if self.field is not None:
            payload["field"] = self.field
        return payload

    def to_jsonrpc_error(
        self, *, jsonrpc_id: Any, code: int = TOOL_ERROR_CODE
    ) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": jsonrpc_id,
            "error": {
                "code": code,
                "message": self.message,
                "data": self.data(),
            },
        }


def normalize_tool_error(component: str, status: int | None, body: Any) -> ToolError:
    """Build the normalized :class:`ToolError` for a target error response.

    ``status`` drives the category; the body is only consulted for the TMF
    ``reason`` (on ``validation_error``, ``authorization_denied``,
    ``not_found`` and ``state_conflict``) and the invalid ``field`` (on
    ``validation_error`` only). Free-text messages are never copied.
    """
    category = category_for_status(status)
    mapping = _tmf_error_mapping(body)
    reason = _extract_reason(mapping) if category in REASON_CATEGORIES else None
    field = _extract_mapping_field(mapping) if category == VALIDATION_ERROR else None
    return ToolError(component=component, category=category, reason=reason, field=field)
