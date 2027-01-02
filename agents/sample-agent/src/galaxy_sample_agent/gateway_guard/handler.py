"""Gateway-guard Lambda entry point for both AgentCore Gateway interception points.

Design › Handlers and modules › Gateway-guard Lambda: one Lambda, both
``REQUEST`` and ``RESPONSE`` interception points, ``passRequestHeaders: true``.
The handler is stateless and idempotent (the gateway may retry an invocation;
the same input yields the same output), dispatches through
:mod:`interceptor`, has no data permissions and reads no secret. It logs
**only** the MCP method, tool name, component, category and correlation id —
never headers, tokens or bodies (threat-model H-4 / I-12 / A-1).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from aws_lambda_powertools import Logger

from galaxy_sample_agent.gateway_guard import interceptor
from galaxy_sample_agent.gateway_guard.config import CORRELATION_ID_HEADER, GuardConfig
from galaxy_sample_agent.gateway_guard.interceptor import lookup_header

__all__ = ["lambda_handler"]

_logger = Logger()

_METHOD_RE: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_./-]{0,63}$")
_TOOL_NAME_RE: Final = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")
_CORRELATION_ID_RE: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_OK_CATEGORY: Final = "ok"
_KNOWN_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "validation_error",
        "unauthenticated",
        "authorization_denied",
        "not_found",
        "state_conflict",
        "unavailable",
        "timeout",
        "internal",
        "no_acting_user",
        "invalid_request",
        "unknown_tool",
    }
)


def _mcp(event: Any) -> Mapping[str, Any]:
    if not isinstance(event, Mapping):
        return {}
    mcp = event.get("mcp")
    return mcp if isinstance(mcp, Mapping) else {}


def _gateway_request(event: Any) -> Mapping[str, Any]:
    request = _mcp(event).get("gatewayRequest")
    return request if isinstance(request, Mapping) else {}


def _request_body(event: Any) -> Mapping[str, Any]:
    body = _gateway_request(event).get("body")
    return body if isinstance(body, Mapping) else {}


def _output_category(output: Mapping[str, Any]) -> str:
    """The short-circuit/error category of the output, or ``ok`` on success."""
    mcp = output.get("mcp")
    if isinstance(mcp, Mapping):
        response = mcp.get("transformedGatewayResponse")
        if isinstance(response, Mapping):
            body = response.get("body")
            if isinstance(body, Mapping):
                error = body.get("error")
                if isinstance(error, Mapping):
                    data = error.get("data")
                    if isinstance(data, Mapping):
                        category = data.get("category")
                        if isinstance(category, str) and category in _KNOWN_CATEGORIES:
                            return category
    return _OK_CATEGORY


def _log_fields(
    event: Any, output: Mapping[str, Any], config: GuardConfig
) -> dict[str, Any]:
    """The only fields the guard logs: method, tool, component, category, corr."""
    body = _request_body(event)
    method_value = body.get("method")
    method = (
        method_value
        if isinstance(method_value, str) and _METHOD_RE.fullmatch(method_value)
        else None
    )
    params = body.get("params")
    name = params.get("name") if isinstance(params, Mapping) else None
    tool = name if isinstance(name, str) and _TOOL_NAME_RE.fullmatch(name) else None
    component = (
        config.tool_component_map.get(tool)
        if tool is not None and config.knows_tool(tool)
        else None
    )
    headers = _gateway_request(event).get("headers")
    header_map: Mapping[str, Any] = headers if isinstance(headers, Mapping) else {}
    correlation_value, correlation_malformed = lookup_header(
        header_map, CORRELATION_ID_HEADER
    )
    correlation_id = (
        correlation_value
        if not correlation_malformed
        and correlation_value is not None
        and _CORRELATION_ID_RE.fullmatch(correlation_value)
        else None
    )
    return {
        "mcp_method": method,
        "tool": tool,
        "component": component,
        "category": _output_category(output),
        "correlation_id": correlation_id,
    }


def lambda_handler(event: Any, context: Any = None) -> dict[str, Any]:
    """AgentCore Gateway interceptor entry (REQUEST and RESPONSE payloads)."""
    config = GuardConfig.from_env()
    output = interceptor.intercept(event, config=config)
    _logger.info(
        "gateway_guard_interception",
        extra=_log_fields(event, output, config),
    )
    return output
