"""MCP streamable-HTTP client for the AgentCore Gateway (task 2.4).

Design › Handlers and modules (`runtime/gateway_client.py`), design ›
Integration › AgentCore Gateway, design › Runtime HTTP contract, threat-model
I-1 / I-11 / I-12.

The runtime reaches Galaxy only through the AgentCore Gateway (MCP over
streamable HTTP, ``GALAXY_GATEWAY_URL``):

* ``tools/list`` — discovery, cached per process for 300 s, schema only, the
  runtime M2M bearer only (no caller token, no idempotency key);
* ``tools/call`` — per request with the acting user's token on
  ``X-Galaxy-Caller-Token`` (header only, never in the JSON-RPC body), the
  runtime M2M bearer on ``Authorization``, the request's ``X-Correlation-Id``
  and — for side-effecting calls only — ``X-Galaxy-Idempotency-Key``.

A JSON-RPC error from the gateway (the guard's normalised component error, the
guard's own refusal or the gateway's unknown-tool error) is parsed into one
typed :class:`ToolError` whose ``message`` is ``"<component>: <category>"`` and
whose ``data`` carries ``{component, category, reason?, field?}``. Raw gateway
messages, addresses, bodies, tokens and session ids never appear in a log line
or an error message.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, NoReturn

from galaxy_sample_agent.runtime import m2m

__all__ = [
    "ACCEPT_VALUE",
    "AUTHORIZATION_HEADER",
    "CALLER_TOKEN_HEADER",
    "CORRELATION_HEADER",
    "GATEWAY_TIMEOUT_SECONDS",
    "GATEWAY_URL_ENV",
    "IDEMPOTENCY_HEADER",
    "MCP_CLIENT_NAME",
    "MCP_CLIENT_VERSION",
    "MCP_PROTOCOL_VERSION",
    "PROTOCOL_VERSION_HEADER",
    "REQUEST_TIMEOUT_SECONDS",
    "SESSION_HEADER",
    "TOOLS_CACHE_TTL_SECONDS",
    "TOOL_ERROR_CATEGORIES",
    "GatewayConnectionError",
    "GatewayHttpResponse",
    "GatewayMcpClient",
    "GatewayTimeoutError",
    "GatewayTransport",
    "ToolDefinition",
    "ToolError",
    "ToolResult",
    "get_gateway_client",
    "reset_gateway_client",
]

_logger = logging.getLogger(__name__)

#: The gateway endpoint, set by AgentCoreStack configuration (``gatewayUrl``).
GATEWAY_URL_ENV: Final[str] = "GALAXY_GATEWAY_URL"

#: ``tools/list`` is cached per process for 300 s (design › Integration).
TOOLS_CACHE_TTL_SECONDS: Final[float] = 300.0

#: Bound every gateway request (design › NFRs: gateway overhead budget 150 ms
#: p95, read tool end-to-end ≤ 1 s p95; the timeout is a hard ceiling only).
GATEWAY_TIMEOUT_SECONDS: Final[float] = 15.0
REQUEST_TIMEOUT_SECONDS: Final[float] = GATEWAY_TIMEOUT_SECONDS

#: MCP protocol version pinned in the gateway's ``supportedVersions``
#: (design › AgentCore CDK shapes; mcp 2.4.1 client).
MCP_PROTOCOL_VERSION: Final[str] = "2025-03-26"
MCP_CLIENT_NAME: Final[str] = "galaxy-sample-agent"
MCP_CLIENT_VERSION: Final[str] = "0.1.0"

AUTHORIZATION_HEADER: Final[str] = "Authorization"
CALLER_TOKEN_HEADER: Final[str] = "X-Galaxy-Caller-Token"
CORRELATION_HEADER: Final[str] = "X-Correlation-Id"
IDEMPOTENCY_HEADER: Final[str] = "X-Galaxy-Idempotency-Key"
SESSION_HEADER: Final[str] = "Mcp-Session-Id"
PROTOCOL_VERSION_HEADER: Final[str] = "MCP-Protocol-Version"
ACCEPT_VALUE: Final[str] = "application/json, text/event-stream"

_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_REASON_CHARS: Final[int] = 300

#: Categories of the typed tool-error vocabulary (design › Error model, ›
#: Interceptor contract). ``unknown_tool``, ``no_acting_user`` and
#: ``invalid_request`` are the gateway/guard's own refusals; the eight
#: component categories are produced by the response interceptor.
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

#: HTTP status -> category for a gateway response with no JSON-RPC error body
#: (the component categories arrive inside the JSON-RPC error ``data``).
_HTTP_STATUS_CATEGORIES: Final[Mapping[int, str]] = {
    400: "invalid_request",
    401: "unauthenticated",
    403: "unauthenticated",
    404: "not_found",
    409: "state_conflict",
    429: "unavailable",
    500: "internal",
    502: "internal",
    503: "unavailable",
    504: "timeout",
}


@dataclass(frozen=True)
class GatewayHttpResponse:
    """The gateway HTTP result returned by an injected transport."""

    status: int
    body: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)


#: ``(method, url, headers, body, timeout_s) -> GatewayHttpResponse``.
GatewayTransport = Callable[
    [str, str, Mapping[str, str], bytes, float], GatewayHttpResponse
]


class GatewayTimeoutError(Exception):
    """The gateway transport timed out (without a response)."""


class GatewayConnectionError(Exception):
    """The gateway transport could not be reached (connection failure)."""


@dataclass(frozen=True)
class ToolDefinition:
    """One gateway tool from ``tools/list``: name, description, JSON schema."""

    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class ToolResult:
    """The result of a successful ``tools/call``."""

    tool: str
    text: str
    is_error: bool = False
    structured_content: Mapping[str, Any] | None = None


class ToolError(Exception):
    """A typed tool failure (design › Error model).

    ``message`` is always ``"<component>: <category>"``; ``data`` carries
    ``{"component", "category"}`` plus ``reason`` / ``field`` when the
    component provided them. Never carries a raw gateway message, address,
    token, credential or body.
    """

    def __init__(
        self,
        *,
        component: str,
        category: str,
        reason: str | None = None,
        field: str | None = None,
        tool: str | None = None,
    ) -> None:
        if category not in TOOL_ERROR_CATEGORIES:
            raise ValueError(f"unknown tool error category: {category!r}")
        self.component = component if component else "gateway"
        self.category = category
        self.reason = reason
        self.field = field
        self.tool = tool
        super().__init__(self.message)

    @property
    def message(self) -> str:
        return f"{self.component}: {self.category}"

    @property
    def data(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "component": self.component,
            "category": self.category,
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        if self.field is not None:
            payload["field"] = self.field
        return payload

    def as_tool_result(self) -> dict[str, Any]:
        """The payload handed back to the model as the tool result."""
        return {"error": {"message": self.message, "data": self.data}}

    def __str__(self) -> str:
        return self.message


def _default_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout_s: float,
) -> GatewayHttpResponse:
    """Production transport: one bounded ``urllib`` HTTPS request.

    Transport failures surface only as the exception type: an HTTP error
    status keeps its code and body (parsed for a JSON-RPC error by the client),
    a timeout raises :class:`GatewayTimeoutError` and any other connection
    failure raises :class:`GatewayConnectionError`.
    """
    request = urllib.request.Request(
        url, data=body, headers=dict(headers), method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return GatewayHttpResponse(
                status=int(response.status),
                body=raw,
                headers={
                    str(key).lower(): str(value)
                    for key, value in response.headers.items()
                },
            )
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
        return GatewayHttpResponse(
            status=int(exc.code),
            body=raw,
            headers={
                str(key).lower(): str(value) for key, value in exc.headers.items()
            },
        )
    except TimeoutError as exc:
        raise GatewayTimeoutError(type(exc).__name__) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise GatewayTimeoutError(type(exc.reason).__name__) from exc
        raise GatewayConnectionError(type(exc).__name__) from exc
    except OSError as exc:
        raise GatewayConnectionError(type(exc).__name__) from exc


def _header_map(headers: Mapping[str, str]) -> dict[str, str]:
    """Case-insensitive view of a response header map."""
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _sanitize_text(value: Any) -> str | None:
    """Printable, bounded form of a component ``reason``/``field`` value."""
    if not isinstance(value, str):
        return None
    printable = "".join(ch for ch in value if ch.isprintable()).strip()
    if not printable:
        return None
    return printable[:_MAX_REASON_CHARS]


def _sse_messages(body: str) -> list[dict[str, Any]]:
    """Extract JSON-RPC messages from an SSE-framed response body."""
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []
    for line in body.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip())
        elif not line.strip() and data_lines:
            _append_json_message(messages, "\n".join(data_lines))
            data_lines = []
    if data_lines:
        _append_json_message(messages, "\n".join(data_lines))
    return messages


def _append_json_message(messages: list[dict[str, Any]], raw: str) -> None:
    if not raw.strip():
        return
    try:
        parsed: Any = json.loads(raw)
    except ValueError:
        return
    if isinstance(parsed, dict):
        messages.append(parsed)


def _parse_rpc_messages(body: str, content_type: str) -> list[dict[str, Any]]:
    """The JSON-RPC messages carried by a gateway response body."""
    if "text/event-stream" in content_type.lower():
        return _sse_messages(body)
    text = body.strip()
    if not text:
        return []
    try:
        parsed: Any = json.loads(text)
    except ValueError:
        return []
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _category_for_status(status: int) -> str:
    """Category for a gateway HTTP status with no JSON-RPC error body."""
    return _HTTP_STATUS_CATEGORIES.get(status, "internal")


def _category_from_rpc_error(error: Mapping[str, Any], data: Mapping[str, Any]) -> str:
    """The typed category of one JSON-RPC error object."""
    raw_category = data.get("category")
    if isinstance(raw_category, str) and raw_category:
        if raw_category in TOOL_ERROR_CATEGORIES:
            return raw_category
        return "internal"
    code = error.get("code")
    if isinstance(code, int):
        by_code: Mapping[int, str] = {
            -32001: "no_acting_user",
            -32601: "unknown_tool",
            -32602: "validation_error",
            -32700: "invalid_request",
            -32600: "invalid_request",
            -32603: "internal",
        }
        if code in by_code:
            return by_code[code]
    message = error.get("message")
    if isinstance(message, str) and "unknown tool" in message.lower():
        return "unknown_tool"
    return "internal"


class GatewayMcpClient:
    """MCP streamable-HTTP client: ``tools/list`` (cached) and ``tools/call``."""

    def __init__(
        self,
        *,
        gateway_url: str | None = None,
        token_provider: Callable[[], str] | None = None,
        transport: GatewayTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        timeout_s: float = GATEWAY_TIMEOUT_SECONDS,
        tools_cache_ttl_s: float = TOOLS_CACHE_TTL_SECONDS,
    ) -> None:
        self._gateway_url_override = gateway_url
        self._token_provider = token_provider
        self._transport = transport
        self._monotonic = monotonic
        self._timeout_s = timeout_s
        self._tools_cache_ttl_s = tools_cache_ttl_s
        self._lock = threading.RLock()
        self._session_id: str | None = None
        self._protocol_version: str = MCP_PROTOCOL_VERSION
        self._initialized = False
        self._tools_cache: tuple[float, tuple[ToolDefinition, ...]] | None = None
        self._next_id = 0

    # -- teardown helpers ---------------------------------------------------

    def reset_tools_cache(self) -> None:
        """Drop the cached ``tools/list`` result (test teardown)."""
        with self._lock:
            self._tools_cache = None

    def reset_session(self) -> None:
        """Drop the MCP session so the next request re-initializes."""
        with self._lock:
            self._session_id = None
            self._initialized = False

    # -- public API ---------------------------------------------------------

    def list_tools(self, *, correlation_id: str) -> tuple[ToolDefinition, ...]:
        """Return the gateway's exposed tools (``tools/list``, cached 300 s).

        Discovery carries the runtime M2M bearer only: never the acting user's
        token and never an idempotency key.
        """
        self._validate_header_value("correlation_id", correlation_id)
        with self._lock:
            cached = self._tools_cache
            if cached is not None and self._monotonic() < cached[0]:
                return cached[1]
            self._ensure_session(correlation_id)
            token = self._bearer()
            request_id = self._next_request_id()
            result = self._post(
                "tools/list",
                {},
                request_id=request_id,
                token=token,
                correlation_id=correlation_id,
                component="gateway",
                tool=None,
            )
            tools = self._parse_tools(result)
            self._tools_cache = (
                self._monotonic() + self._tools_cache_ttl_s,
                tools,
            )
            return tools

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        caller_token: str,
        correlation_id: str,
        idempotency_key: str | None = None,
        component: str | None = None,
    ) -> ToolResult:
        """Call one gateway tool as the acting user.

        ``caller_token`` travels only on ``X-Galaxy-Caller-Token``;
        ``idempotency_key`` (side-effecting calls only) travels only on
        ``X-Galaxy-Idempotency-Key``. A JSON-RPC error raises :class:`ToolError`.
        """
        if not isinstance(name, str) or not name.strip():
            self._invalid_request("tool", tool=None)
        if not isinstance(arguments, Mapping):
            self._invalid_request("arguments", tool=name)
        if not isinstance(caller_token, str) or not caller_token.strip():
            self._invalid_request("caller_token", tool=name)
        self._validate_header_value("correlation_id", correlation_id, tool=name)
        if idempotency_key is not None:
            self._validate_header_value("idempotency_key", idempotency_key, tool=name)

        component_name = component if component else "gateway"
        with self._lock:
            self._ensure_session(correlation_id)
            token = self._bearer()
            request_id = self._next_request_id()
            result = self._post(
                "tools/call",
                {"name": name, "arguments": dict(arguments)},
                request_id=request_id,
                token=token,
                correlation_id=correlation_id,
                caller_token=caller_token,
                idempotency_key=idempotency_key,
                component=component_name,
                tool=name,
            )
        return self._parse_tool_result(name, result, component=component_name)

    # -- internals ----------------------------------------------------------

    def _resolve_gateway_url(self) -> str:
        url = (
            self._gateway_url_override
            if self._gateway_url_override is not None
            else os.environ.get(GATEWAY_URL_ENV, "")
        )
        if not isinstance(url, str) or not url.strip():
            self._fail(
                tool=None,
                component="gateway",
                category="unavailable",
                correlation_id="",
                field="gateway_url",
            )
        return url

    def _bearer(self) -> str:
        provider = (
            self._token_provider
            if self._token_provider is not None
            else m2m.m2m_token_provider()
        )
        token: Any = None
        try:
            token = provider()
        except Exception:  # noqa: BLE001 — type-only failure, never the secret
            token = None
        if not isinstance(token, str) or not token.strip():
            raise ToolError(component="gateway", category="unauthenticated")
        return token

    def _next_request_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _validate_header_value(
        self, name: str, value: Any, *, tool: str | None = None
    ) -> None:
        if not isinstance(value, str) or not _CORRELATION_ID_RE.match(value):
            self._invalid_request(name, tool=tool)

    def _invalid_request(self, field_name: str, *, tool: str | None) -> NoReturn:
        raise ToolError(
            component="gateway",
            category="invalid_request",
            field=field_name,
            tool=tool,
        )

    def _fail(
        self,
        *,
        tool: str | None,
        component: str,
        category: str,
        correlation_id: str,
        reason: str | None = None,
        field: str | None = None,
    ) -> NoReturn:
        _logger.warning(
            "gateway request failed tool=%s component=%s category=%s correlation_id=%s",
            tool if tool is not None else "-",
            component,
            category,
            correlation_id,
        )
        raise ToolError(
            component=component,
            category=category,
            reason=reason,
            field=field,
            tool=tool,
        )

    def _request_headers(
        self,
        *,
        token: str,
        correlation_id: str,
        caller_token: str | None,
        idempotency_key: str | None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            AUTHORIZATION_HEADER: f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": ACCEPT_VALUE,
            CORRELATION_HEADER: correlation_id,
        }
        if caller_token is not None:
            headers[CALLER_TOKEN_HEADER] = caller_token
        if idempotency_key is not None:
            headers[IDEMPOTENCY_HEADER] = idempotency_key
        if self._session_id is not None:
            headers[SESSION_HEADER] = self._session_id
            headers[PROTOCOL_VERSION_HEADER] = self._protocol_version
        return headers

    def _post(
        self,
        method: str,
        params: Mapping[str, Any] | None,
        *,
        request_id: int | None,
        token: str,
        correlation_id: str,
        component: str,
        tool: str | None,
        caller_token: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any] | None:
        """POST one JSON-RPC message and return its ``result`` object."""
        url = self._resolve_gateway_url()
        headers = self._request_headers(
            token=token,
            correlation_id=correlation_id,
            caller_token=caller_token,
            idempotency_key=idempotency_key,
        )
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            message["id"] = request_id
        if params is not None:
            message["params"] = dict(params)
        body = json.dumps(
            message, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")

        transport = (
            self._transport if self._transport is not None else _default_transport
        )
        response: Any = None
        failed_category: str | None = None
        try:
            response = transport("POST", url, headers, body, self._timeout_s)
        except GatewayTimeoutError:
            failed_category = "timeout"
        except GatewayConnectionError:
            failed_category = "unavailable"
        except Exception:  # noqa: BLE001 — any transport failure is unavailable
            failed_category = "unavailable"
        if failed_category is not None:
            self._fail(
                tool=tool,
                component=component,
                category=failed_category,
                correlation_id=correlation_id,
            )
        if not isinstance(response, GatewayHttpResponse) or not isinstance(
            response.status, int
        ):
            self._fail(
                tool=tool,
                component=component,
                category="internal",
                correlation_id=correlation_id,
            )

        # Capture the MCP session id issued by initialize (stateful gateway).
        if method == "initialize":
            session_id = _header_map(response.headers).get(SESSION_HEADER.lower())
            if isinstance(session_id, str) and session_id.strip():
                self._session_id = session_id.strip()

        content_type = _header_map(response.headers).get("content-type", "")
        messages = _parse_rpc_messages(
            response.body if isinstance(response.body, str) else "",
            content_type,
        )
        if request_id is None:
            # A notification has no JSON-RPC response; an HTTP error status
            # still maps to a typed error.
            if response.status >= 400:
                self._fail(
                    tool=tool,
                    component=component,
                    category=_category_for_status(response.status),
                    correlation_id=correlation_id,
                )
            return None

        matching = [
            item
            for item in messages
            if item.get("id") == request_id and ("result" in item or "error" in item)
        ]
        if not matching:
            # A spec-correct server may return the JSON-RPC error at a non-2xx
            # status; a body without one maps by HTTP status.
            if response.status >= 400:
                self._fail(
                    tool=tool,
                    component=component,
                    category=_category_for_status(response.status),
                    correlation_id=correlation_id,
                )
            self._fail(
                tool=tool,
                component=component,
                category="internal",
                correlation_id=correlation_id,
            )
        reply = matching[0]
        error = reply.get("error")
        if isinstance(error, dict):
            self._raise_rpc_error(
                error,
                component=component,
                tool=tool,
                correlation_id=correlation_id,
            )
        result = reply.get("result")
        if isinstance(result, dict):
            return result
        return {}

    def _raise_rpc_error(
        self,
        error: Mapping[str, Any],
        *,
        component: str,
        tool: str | None,
        correlation_id: str,
    ) -> NoReturn:
        """Map one JSON-RPC error object to the typed tool error vocabulary.

        The category comes from ``error.data.category`` when the guard's
        response interceptor produced it, else from the JSON-RPC error code
        (``-32601`` unknown tool, ``-32001`` no acting user, ``-32602``
        validation, ``-32700``/``-32600`` invalid request). The raw gateway
        message is never echoed.
        """
        raw_data = error.get("data")
        data: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else {}
        raw_component = data.get("component")
        category = _category_from_rpc_error(error, data)
        component_name = (
            raw_component
            if isinstance(raw_component, str) and raw_component
            else component
        )
        reason = _sanitize_text(data.get("reason"))
        field_value = _sanitize_text(data.get("field"))
        self._fail(
            tool=tool,
            component=component_name,
            category=category,
            correlation_id=correlation_id,
            reason=reason,
            field=field_value,
        )

    def _ensure_session(self, correlation_id: str) -> None:
        """Initialize the MCP session once per process (``initialize`` + notification)."""
        if self._initialized:
            return
        token = self._bearer()
        request_id = self._next_request_id()
        result = self._post(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": MCP_CLIENT_NAME,
                    "version": MCP_CLIENT_VERSION,
                },
            },
            request_id=request_id,
            token=token,
            correlation_id=correlation_id,
            component="gateway",
            tool=None,
        )
        negotiated = result.get("protocolVersion") if isinstance(result, dict) else None
        if isinstance(negotiated, str) and negotiated:
            self._protocol_version = negotiated
        self._post(
            "notifications/initialized",
            None,
            request_id=None,
            token=token,
            correlation_id=correlation_id,
            component="gateway",
            tool=None,
        )
        self._initialized = True

    def _parse_tools(
        self, result: Mapping[str, Any] | None
    ) -> tuple[ToolDefinition, ...]:
        raw_tools = result.get("tools") if isinstance(result, Mapping) else None
        if not isinstance(raw_tools, list):
            self._fail(
                tool=None,
                component="gateway",
                category="internal",
                correlation_id="",
            )
        definitions: list[ToolDefinition] = []
        for item in raw_tools:
            if not isinstance(item, Mapping):
                self._fail(
                    tool=None,
                    component="gateway",
                    category="internal",
                    correlation_id="",
                )
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                self._fail(
                    tool=None,
                    component="gateway",
                    category="internal",
                    correlation_id="",
                )
            description = item.get("description")
            input_schema = item.get("inputSchema")
            definitions.append(
                ToolDefinition(
                    name=name,
                    description=description if isinstance(description, str) else "",
                    input_schema=input_schema
                    if isinstance(input_schema, Mapping)
                    else {"type": "object", "properties": {}},
                )
            )
        return tuple(definitions)

    def _parse_tool_result(
        self,
        name: str,
        result: Mapping[str, Any] | None,
        *,
        component: str,
    ) -> ToolResult:
        payload = result if isinstance(result, Mapping) else {}
        raw_content = payload.get("content")
        if raw_content is not None and not isinstance(raw_content, list):
            raise ToolError(component=component, category="internal", tool=name)
        texts: list[str] = []
        if isinstance(raw_content, list):
            for block in raw_content:
                if isinstance(block, Mapping) and block.get("type") == "text":
                    text_value = block.get("text")
                    if isinstance(text_value, str):
                        texts.append(text_value)
        structured = payload.get("structuredContent")
        return ToolResult(
            tool=name,
            text="".join(texts),
            is_error=bool(payload.get("isError", False)),
            structured_content=structured if isinstance(structured, Mapping) else None,
        )


_default_client: GatewayMcpClient | None = None


def get_gateway_client() -> GatewayMcpClient:
    """Process-level gateway client (holds the 300 s ``tools/list`` cache)."""
    global _default_client
    if _default_client is None:
        _default_client = GatewayMcpClient()
    return _default_client


def reset_gateway_client() -> None:
    """Drop the process-level client (test teardown)."""
    global _default_client
    _default_client = None
