"""Gateway-guard REQUEST/RESPONSE interceptor (design › Interceptor contract).

One stateless handler serves both AgentCore Gateway interception points:

* **REQUEST** — for ``tools/call`` the guard re-validates the acting user's
  token on ``X-Galaxy-Caller-Token`` (User principal only, RS256/JWKS via the
  shared :mod:`galaxy_sample_agent.auth`), refuses missing/invalid/Client-kind
  callers with the exact 401 ``no_acting_user`` short-circuit, refuses a
  malformed correlation id or idempotency key with 400 ``invalid_request``,
  refuses a tool outside the configured map, and emits
  ``transformedGatewayRequest`` carrying ``Authorization: Bearer <user token>``
  (the interceptor override), ``X-Correlation-Id`` and — for the side-effecting
  tool only — ``Idempotency-Key`` copied from ``X-Galaxy-Idempotency-Key``.
  The JSON-RPC body is unchanged; ``X-Galaxy-Caller-Token`` and
  ``X-Galaxy-Idempotency-Key`` are consumed and never returned. Non
  ``tools/call`` methods pass their body through unchanged and require no
  caller token.
* **RESPONSE** — success (``result``) echoes the original ``statusCode`` and
  body unchanged and never copies target headers; a target error is replaced
  by the normalized JSON-RPC error from :mod:`error_map` with the status kept;
  the guard's own short-circuit refusals pass through unchanged.

No token or header value is logged or echoed; the handler logs only method,
tool, component, category and correlation id.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from galaxy_sample_agent.auth import AuthenticationError, verify_user_access_token
from galaxy_sample_agent.gateway_guard.config import (
    AUTHORIZATION_HEADER,
    CALLER_TOKEN_HEADER,
    CORRELATION_ID_HEADER,
    IDEMPOTENCY_SOURCE_HEADER,
    IDEMPOTENCY_TARGET_HEADER,
    GuardConfig,
)
from galaxy_sample_agent.gateway_guard.error_map import (
    INVALID_REQUEST_CODE,
    normalize_tool_error,
)

__all__ = [
    "GUARD_CATEGORIES",
    "INTERCEPTOR_INPUT_VERSION",
    "INTERCEPTOR_OUTPUT_VERSION",
    "INVALID_REQUEST_CATEGORY",
    "INVALID_REQUEST_CODE",
    "INVALID_REQUEST_MESSAGE",
    "NO_ACTING_USER",
    "REFUSAL_CATEGORY",
    "REFUSAL_CODE",
    "REFUSAL_MESSAGE",
    "UNKNOWN_TOOL_CATEGORY",
    "UNKNOWN_TOOL_CODE",
    "extract_caller_token",
    "handle_request_interception",
    "handle_response_interception",
    "intercept",
    "lookup_header",
]

INTERCEPTOR_INPUT_VERSION: Final = "1.0"
INTERCEPTOR_OUTPUT_VERSION: Final = "1.0"

#: Exact refusal shape (design › Interceptor contract › REQUEST refusal).
REFUSAL_CODE: Final = -32001
REFUSAL_MESSAGE: Final = "unauthorized: no acting user"
REFUSAL_CATEGORY: Final = "no_acting_user"
NO_ACTING_USER: Final = REFUSAL_CATEGORY

#: Malformed correlation/idempotency headers → 400 invalid_request.
INVALID_REQUEST_MESSAGE: Final = "invalid request"
INVALID_REQUEST_CATEGORY: Final = "invalid_request"

#: An unexposed tool name reaching the guard is refused without a target call.
UNKNOWN_TOOL_CODE: Final = -32601
UNKNOWN_TOOL_CATEGORY: Final = "unknown_tool"

#: Guard-originated categories (flow control, not component errors): the
#: RESPONSE interceptor passes these short-circuit bodies through unchanged.
GUARD_CATEGORIES: Final[frozenset[str]] = frozenset(
    {NO_ACTING_USER, INVALID_REQUEST_CATEGORY, UNKNOWN_TOOL_CATEGORY}
)

_TOOLS_CALL: Final = "tools/call"

#: Correlation id and idempotency key pattern (design › Interceptor contract).
_HEADER_VALUE_RE: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

#: Tool name pattern; anything else is a malformed tools/call.
_TOOL_NAME_RE: Final = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


def extract_caller_token(header_value: str | None) -> str | None:
    """The token of an ``X-Galaxy-Caller-Token`` header, else ``None``.

    Accepts the raw token and the ``Bearer <token>`` form (the runtime sends
    the raw token); the returned value carries no scheme.
    """
    if not header_value:
        return None
    value = header_value.strip()
    if not value:
        return None
    scheme, _, remainder = value.partition(" ")
    if scheme.lower() == "bearer":
        value = remainder.strip()
    return value or None


def _resolve_config(config: GuardConfig | None) -> GuardConfig:
    return GuardConfig.from_env() if config is None else config


def _mcp(event: Any) -> Mapping[str, Any] | None:
    if not isinstance(event, Mapping):
        return None
    mcp = event.get("mcp")
    return mcp if isinstance(mcp, Mapping) else None


def _safe_jsonrpc_id(value: Any) -> Any:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _body_id(body: Any) -> Any:
    if isinstance(body, Mapping):
        return _safe_jsonrpc_id(body.get("id"))
    return None


def lookup_header(headers: Mapping[str, Any], name: str) -> tuple[str | None, bool]:
    """Case-insensitive header lookup returning ``(value, malformed)``.

    ``value`` is the single string value (identical duplicates accepted);
    ``malformed`` is true when a matching header carries a non-string value or
    conflicting duplicates. A malformed header is fail-closed at the caller.
    """
    target = name.lower()
    matches: list[Any] = []
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            matches.append(value)
    if not matches:
        return None, False
    if any(not isinstance(value, str) for value in matches):
        return None, True
    first = matches[0]
    if any(other != first for other in matches[1:]):
        return None, True
    return first, False


def _error_response(
    *,
    status_code: int,
    jsonrpc_id: Any,
    code: int,
    message: str,
    data: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "interceptorOutputVersion": INTERCEPTOR_OUTPUT_VERSION,
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": status_code,
                "body": {
                    "jsonrpc": "2.0",
                    "id": jsonrpc_id,
                    "error": {
                        "code": code,
                        "message": message,
                        "data": dict(data),
                    },
                },
            }
        },
    }


def _refusal_output(jsonrpc_id: Any) -> dict[str, Any]:
    return _error_response(
        status_code=401,
        jsonrpc_id=jsonrpc_id,
        code=REFUSAL_CODE,
        message=REFUSAL_MESSAGE,
        data={"category": NO_ACTING_USER},
    )


def _invalid_request_output(jsonrpc_id: Any) -> dict[str, Any]:
    return _error_response(
        status_code=400,
        jsonrpc_id=jsonrpc_id,
        code=INVALID_REQUEST_CODE,
        message=INVALID_REQUEST_MESSAGE,
        data={"category": INVALID_REQUEST_CATEGORY},
    )


def _unknown_tool_output(jsonrpc_id: Any, tool_name: str) -> dict[str, Any]:
    return _error_response(
        status_code=404,
        jsonrpc_id=jsonrpc_id,
        code=UNKNOWN_TOOL_CODE,
        message=f"unknown tool: {tool_name}",
        data={"category": UNKNOWN_TOOL_CATEGORY},
    )


def _transformed_request(
    body: Mapping[str, Any], *, headers: Mapping[str, str] | None = None
) -> dict[str, Any]:
    transformed: dict[str, Any] = {"body": body}
    if headers is not None:
        transformed["headers"] = dict(headers)
    return {
        "interceptorOutputVersion": INTERCEPTOR_OUTPUT_VERSION,
        "mcp": {"transformedGatewayRequest": transformed},
    }


def _transformed_response(status_code: int, body: Any) -> dict[str, Any]:
    return {
        "interceptorOutputVersion": INTERCEPTOR_OUTPUT_VERSION,
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": status_code,
                "body": body,
            }
        },
    }


def handle_request_interception(
    event: Any, config: GuardConfig | None = None
) -> dict[str, Any]:
    """Handle a REQUEST interception payload (gateway → guard).

    Returns ``transformedGatewayRequest`` on success or the short-circuit
    ``transformedGatewayResponse`` refusal (401 ``no_acting_user``, 400
    ``invalid_request``, 404 ``unknown_tool``) with no target call.
    """
    resolved = _resolve_config(config)
    mcp = _mcp(event)
    if mcp is None:
        return _invalid_request_output(None)
    gateway_request = mcp.get("gatewayRequest")
    if not isinstance(gateway_request, Mapping):
        return _invalid_request_output(None)
    body = gateway_request.get("body")
    if not isinstance(body, Mapping):
        return _invalid_request_output(None)
    jsonrpc_id = _body_id(body)

    method = body.get("method")
    if not isinstance(method, str) or not method:
        return _invalid_request_output(jsonrpc_id)
    if method != _TOOLS_CALL:
        # Tool discovery (tools/list, initialize, ping, …) is not a component
        # call: the body passes through unchanged and no caller token is read.
        return _transformed_request(body)

    params = body.get("params")
    tool_name = params.get("name") if isinstance(params, Mapping) else None
    if not isinstance(tool_name, str) or not _TOOL_NAME_RE.fullmatch(tool_name):
        return _invalid_request_output(jsonrpc_id)

    headers = gateway_request.get("headers")
    header_map: Mapping[str, Any] = headers if isinstance(headers, Mapping) else {}

    caller_value, caller_malformed = lookup_header(header_map, CALLER_TOKEN_HEADER)
    caller_token = extract_caller_token(caller_value)
    if caller_malformed or caller_token is None:
        return _refusal_output(jsonrpc_id)
    try:
        verify_user_access_token(caller_token, resolved.auth)
    except AuthenticationError:
        return _refusal_output(jsonrpc_id)
    except Exception:  # noqa: BLE001 — any verification failure fails closed
        return _refusal_output(jsonrpc_id)

    if not resolved.knows_tool(tool_name):
        return _unknown_tool_output(jsonrpc_id, tool_name)

    correlation_id, correlation_malformed = lookup_header(
        header_map, CORRELATION_ID_HEADER
    )
    if (
        correlation_malformed
        or correlation_id is None
        or not _HEADER_VALUE_RE.fullmatch(correlation_id)
    ):
        return _invalid_request_output(jsonrpc_id)

    idempotency_key, idempotency_malformed = lookup_header(
        header_map, IDEMPOTENCY_SOURCE_HEADER
    )
    if idempotency_malformed:
        return _invalid_request_output(jsonrpc_id)
    if idempotency_key is not None and not _HEADER_VALUE_RE.fullmatch(idempotency_key):
        return _invalid_request_output(jsonrpc_id)

    out_headers: dict[str, str] = {
        AUTHORIZATION_HEADER: f"Bearer {caller_token}",
        CORRELATION_ID_HEADER: correlation_id,
    }
    if resolved.is_side_effecting(tool_name):
        if idempotency_key is None:
            return _invalid_request_output(jsonrpc_id)
        out_headers[IDEMPOTENCY_TARGET_HEADER] = idempotency_key

    return _transformed_request(body, headers=out_headers)


def _response_id(request_body: Any, response_body: Any) -> Any:
    for candidate_body in (request_body, response_body):
        if isinstance(candidate_body, Mapping):
            candidate = _safe_jsonrpc_id(candidate_body.get("id"))
            if candidate is not None:
                return candidate
    return None


def _response_status(gateway_response: Mapping[str, Any]) -> int | None:
    value = gateway_response.get("statusCode")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _tool_name(request_body: Any) -> str | None:
    if not isinstance(request_body, Mapping):
        return None
    params = request_body.get("params")
    if not isinstance(params, Mapping):
        return None
    name = params.get("name")
    if isinstance(name, str) and _TOOL_NAME_RE.fullmatch(name):
        return name
    return None


def _is_guard_refusal_body(body: Any) -> bool:
    if not isinstance(body, Mapping):
        return False
    error = body.get("error")
    if not isinstance(error, Mapping):
        return False
    data = error.get("data")
    if not isinstance(data, Mapping) or "component" in data:
        return False
    category = data.get("category")
    return isinstance(category, str) and category in GUARD_CATEGORIES


def _response_is_success(status: int | None, body: Any) -> bool:
    if status is not None and not 200 <= status < 300:
        return False
    return not (isinstance(body, Mapping) and "error" in body and "result" not in body)


def handle_response_interception(
    event: Any, config: GuardConfig | None = None
) -> dict[str, Any]:
    """Handle a RESPONSE interception payload (gateway → guard).

    Success echoes the original ``statusCode`` and body unchanged (target
    headers are dropped); a target error is replaced by the normalized
    JSON-RPC tool error with the status kept; the guard's own short-circuit
    refusals pass through unchanged.
    """
    resolved = _resolve_config(config)
    mcp = _mcp(event)
    if mcp is None:
        return _invalid_request_output(None)
    gateway_response = mcp.get("gatewayResponse")
    if not isinstance(gateway_response, Mapping):
        return _invalid_request_output(None)

    gateway_request = mcp.get("gatewayRequest")
    request_map: Mapping[str, Any] = (
        gateway_request if isinstance(gateway_request, Mapping) else {}
    )
    request_body = request_map.get("body")
    response_body = gateway_response.get("body")
    jsonrpc_id = _response_id(request_body, response_body)
    status = _response_status(gateway_response)
    component = resolved.component_for(_tool_name(request_body))

    if _is_guard_refusal_body(response_body):
        return _transformed_response(
            status if status is not None else 400, response_body
        )
    if _response_is_success(status, response_body):
        return _transformed_response(
            status if status is not None else 200, response_body
        )

    tool_error = normalize_tool_error(component, status, response_body)
    return _transformed_response(
        status if status is not None else 500,
        tool_error.to_jsonrpc_error(jsonrpc_id=jsonrpc_id),
    )


def intercept(event: Any, config: GuardConfig | None = None) -> dict[str, Any]:
    """Dispatch one gateway interceptor invocation to REQUEST or RESPONSE.

    A payload carrying ``mcp.gatewayResponse`` is a RESPONSE interception;
    anything else is treated as REQUEST. Malformed payloads fail closed with
    a 400 ``invalid_request`` short-circuit.
    """
    mcp = _mcp(event)
    if mcp is None:
        return _invalid_request_output(None)
    if mcp.get("gatewayResponse") is not None:
        return handle_response_interception(event, config=config)
    return handle_request_interception(event, config=config)
