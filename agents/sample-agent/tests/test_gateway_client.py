"""MCP streamable-HTTP gateway client (task 2.4).

Covers design › Handlers and modules (`runtime/gateway_client.py`), design ›
Integration › AgentCore Gateway, design › Runtime HTTP contract (headers,
correlation id), and threat-model I-1 / I-12 / I-11:

* `tools/list` is cached per process for 300 s, carries the runtime M2M bearer
  and never a caller token or an idempotency key;
* `tools/call` carries the exact per-request header set: the runtime M2M
  bearer, `X-Galaxy-Caller-Token` (the acting user token, header only), the
  request's `X-Correlation-Id` and `X-Galaxy-Idempotency-Key` for
  side-effecting calls only;
* every JSON-RPC error category becomes a typed tool error
  (`message = "<component>: <category>"`, `data = {component, category,
  reason?, field?}`) with no raw gateway detail echoed;
* no M2M token, caller token or gateway body ever appears in a log line.
"""

from __future__ import annotations

import email.message
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from typing import Any, cast

import pytest

from galaxy_sample_agent.runtime import gateway_client
from galaxy_sample_agent.testing import seams

M2M_TOKEN = "runtime-m2m-token-sentinel"
USER_TOKEN = "user-caller-token-sentinel"
CORRELATION = "corr-123"
IDEMPOTENCY_KEY = "idem-0123456789abcdef0123456789abcdef"
GATEWAY_URL = "https://gateway.example/mcp"
SESSION_ID = "mcp-session-0001"
PROTOCOL_VERSION = "2025-03-26"


def _gc() -> Any:
    """The module under test (typed via the static import)."""
    return gateway_client


def _tools_payload() -> list[dict[str, Any]]:
    """The gateway's `tools/list` result (the four allowlisted tools)."""
    return [
        {
            "name": "listProductSpecification",
            "description": "List product specifications.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "lifecycleStatus": {"type": "string", "enum": ["draft", "active"]},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "getProductSpecification",
            "description": "Get one product specification.",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "updateProductSpecification",
            "description": "Merge-patch a product specification.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "lifecycleStatus": {"type": "string", "enum": ["draft", "active"]},
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_my_notifications",
            "description": "List the calling user's notifications.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "unread": {"type": "boolean"},
                    "category": {"type": "string"},
                    "orderId": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "additionalProperties": False,
            },
        },
    ]


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class CountingTokenProvider:
    def __init__(self, token: str = M2M_TOKEN) -> None:
        self.token = token
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return self.token


class FakeGateway:
    """An in-process MCP streamable-HTTP gateway transport double.

    It answers ``initialize`` (with the ``Mcp-Session-Id`` response header),
    ``notifications/initialized``, ``tools/list`` and ``tools/call``, records
    every request (headers, JSON-RPC payload, timeout) and lets a test script
    the outcome of one tool call (result, JSON-RPC error, raw HTTP status, SSE
    framing or a raised transport failure).
    """

    def __init__(
        self,
        module: Any,
        *,
        tools: list[dict[str, Any]] | None = None,
        session_id: str | None = SESSION_ID,
        sse: bool = False,
    ) -> None:
        self._module = module
        self.tools = tools if tools is not None else _tools_payload()
        self.session_id = session_id
        self.sse = sse
        self.requests: list[dict[str, Any]] = []
        self.outcomes: dict[str, dict[str, Any]] = {}

    def script_result(
        self, tool: str, result: dict[str, Any], *, sse: bool | None = None
    ) -> None:
        self.outcomes[tool] = {"kind": "result", "result": result, "sse": sse}

    def script_error(
        self,
        tool: str,
        error: dict[str, Any],
        *,
        status: int = 200,
        sse: bool | None = None,
    ) -> None:
        self.outcomes[tool] = {
            "kind": "error",
            "error": error,
            "status": status,
            "sse": sse,
        }

    def script_http(self, tool: str, status: int, body: str = "") -> None:
        self.outcomes[tool] = {"kind": "http", "status": status, "body": body}

    def script_raise(self, tool: str, exc: Exception) -> None:
        self.outcomes[tool] = {"kind": "raise", "exc": exc}

    def _respond(self, module: Any, message: dict[str, Any], sse: bool) -> Any:
        if sse:
            body = f"event: message\ndata: {json.dumps(message)}\n\n"
            headers = {"content-type": "text/event-stream"}
        else:
            body = json.dumps(message)
            headers = {"content-type": "application/json"}
        return module.GatewayHttpResponse(status=200, body=body, headers=headers)

    def __call__(
        self,
        http_method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> Any:
        module = self._module
        payload: dict[str, Any] | None = None
        if body:
            parsed: Any = json.loads(body.decode("utf-8"))
            if isinstance(parsed, dict):
                payload = parsed
        self.requests.append(
            {
                "http_method": http_method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "payload": payload,
                "timeout_s": timeout_s,
            }
        )
        if payload is None:
            raise TypeError("gateway request carried no JSON-RPC payload")
        method = payload.get("method")
        if not isinstance(method, str):
            raise TypeError(f"unexpected JSON-RPC method {method!r}")
        if method == "initialize":
            message = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "agentcore-gateway", "version": "1.0.0"},
                },
            }
            resp_headers = {"content-type": "application/json"}
            if self.session_id is not None:
                resp_headers["Mcp-Session-Id"] = self.session_id
            return module.GatewayHttpResponse(
                status=200, body=json.dumps(message), headers=resp_headers
            )
        if method == "notifications/initialized":
            return module.GatewayHttpResponse(status=202, body="", headers={})
        if method == "tools/list":
            message = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"tools": self.tools},
            }
            return self._respond(module, message, self.sse)
        if method == "tools/call":
            name = payload["params"]["name"]
            outcome = self.outcomes.get(
                name,
                {
                    "kind": "result",
                    "result": {"content": [{"type": "text", "text": '{"ok": true}'}]},
                    "sse": None,
                },
            )
            kind = outcome["kind"]
            if kind == "raise":
                raise outcome["exc"]
            if kind == "http":
                return module.GatewayHttpResponse(
                    status=outcome["status"],
                    body=outcome["body"],
                    headers={"content-type": "text/html"},
                )
            scripted_sse = outcome.get("sse")
            sse: bool = bool(scripted_sse) if scripted_sse is not None else self.sse
            if kind == "error":
                message = {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": outcome["error"],
                }
                resp = self._respond(module, message, sse)
                return module.GatewayHttpResponse(
                    status=outcome.get("status", 200),
                    body=resp.body,
                    headers=resp.headers,
                )
            message = {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": outcome["result"],
            }
            return self._respond(module, message, sse)
        raise AssertionError(f"unexpected JSON-RPC method {method!r}")

    def calls(self, method: str) -> list[dict[str, Any]]:
        return [
            request
            for request in self.requests
            if isinstance(request["payload"], dict)
            and request["payload"].get("method") == method
        ]


def _client(
    module: Any,
    gateway: FakeGateway,
    *,
    clock: FakeClock | None = None,
    token_provider: Callable[[], str] | None = None,
    gateway_url: str = GATEWAY_URL,
    transport: Callable[..., Any] | None = None,
) -> Any:
    return module.GatewayMcpClient(
        gateway_url=gateway_url,
        token_provider=token_provider
        if token_provider is not None
        else CountingTokenProvider(),
        transport=transport if transport is not None else gateway,
        monotonic=clock if clock is not None else FakeClock(),
    )


@pytest.fixture(autouse=True)
def _reset_seams() -> Iterator[None]:
    seams.reset_seams()
    yield
    seams.reset_seams()


# ---------------------------------------------------------------------------
# tools/list: M2M bearer only, schema parsing, 300 s per-process cache
# ---------------------------------------------------------------------------


def test_gateway_client__tools_list_sends_only_the_m2m_bearer_and_parses_schemas() -> (
    None
):
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)

    tools = client.list_tools(correlation_id=CORRELATION)

    assert [tool.name for tool in tools] == [
        "listProductSpecification",
        "getProductSpecification",
        "updateProductSpecification",
        "list_my_notifications",
    ]
    listing = tools[0]
    assert listing.description == "List product specifications."
    assert listing.input_schema == _tools_payload()[0]["inputSchema"]

    initialize = gateway.calls("initialize")
    assert len(initialize) == 1
    assert initialize[0]["http_method"] == "POST"
    assert initialize[0]["url"] == GATEWAY_URL
    assert initialize[0]["timeout_s"] == gc.GATEWAY_TIMEOUT_SECONDS
    assert initialize[0]["headers"] == {
        "Authorization": f"Bearer {M2M_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Correlation-Id": CORRELATION,
    }
    assert initialize[0]["payload"] == {
        "jsonrpc": "2.0",
        "id": initialize[0]["payload"]["id"],
        "method": "initialize",
        "params": {
            "protocolVersion": gc.MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {
                "name": gc.MCP_CLIENT_NAME,
                "version": gc.MCP_CLIENT_VERSION,
            },
        },
    }

    notification = gateway.calls("notifications/initialized")
    assert len(notification) == 1
    assert "id" not in notification[0]["payload"]
    assert notification[0]["headers"] == {
        "Authorization": f"Bearer {M2M_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Correlation-Id": CORRELATION,
        "Mcp-Session-Id": SESSION_ID,
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }

    listed = gateway.calls("tools/list")
    assert len(listed) == 1
    assert listed[0]["payload"] == {
        "jsonrpc": "2.0",
        "id": listed[0]["payload"]["id"],
        "method": "tools/list",
        "params": {},
    }
    # tools/list carries the M2M bearer only: no caller token, no idempotency key.
    assert "X-Galaxy-Caller-Token" not in listed[0]["headers"]
    assert "X-Galaxy-Idempotency-Key" not in listed[0]["headers"]
    assert listed[0]["headers"]["Authorization"] == f"Bearer {M2M_TOKEN}"
    assert USER_TOKEN not in json.dumps(listed[0]["payload"])
    assert M2M_TOKEN not in json.dumps(listed[0]["payload"])


def test_gateway_client__tools_list_is_cached_for_300_seconds_per_process() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    clock = FakeClock()
    client = _client(gc, gateway, clock=clock)
    assert gc.TOOLS_CACHE_TTL_SECONDS == 300.0

    first = client.list_tools(correlation_id=CORRELATION)
    second = client.list_tools(correlation_id="corr-other")
    assert len(gateway.calls("tools/list")) == 1
    assert [tool.name for tool in second] == [tool.name for tool in first]
    assert [tool.input_schema for tool in second] == [
        tool.input_schema for tool in first
    ]
    # The discovery session is reused, not re-initialized.
    assert len(gateway.calls("initialize")) == 1

    clock.advance(299.0)
    third = client.list_tools(correlation_id=CORRELATION)
    assert len(gateway.calls("tools/list")) == 1
    assert [tool.name for tool in third] == [tool.name for tool in first]

    clock.advance(1.0)  # 300 s after the cache was filled: expired
    fourth = client.list_tools(correlation_id=CORRELATION)
    assert len(gateway.calls("tools/list")) == 2
    assert [tool.name for tool in fourth] == [tool.name for tool in first]
    assert len(gateway.calls("initialize")) == 1


def test_gateway_client__reset_tools_cache_forces_a_refresh() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)
    client.list_tools(correlation_id=CORRELATION)
    client.reset_tools_cache()
    client.list_tools(correlation_id=CORRELATION)
    assert len(gateway.calls("tools/list")) == 2


# ---------------------------------------------------------------------------
# tools/call: exact per-request header set
# ---------------------------------------------------------------------------


def test_gateway_client__read_tool_call_sends_the_exact_header_set() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_result(
        "listProductSpecification",
        {"content": [{"type": "text", "text": '{"items": [{"id": "ps-2"}]}'}]},
    )
    client = _client(gc, gateway)

    result = client.call_tool(
        "listProductSpecification",
        {"lifecycleStatus": "active"},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )

    assert result.tool == "listProductSpecification"
    assert result.is_error is False
    assert result.text == '{"items": [{"id": "ps-2"}]}'

    calls = gateway.calls("tools/call")
    assert len(calls) == 1
    request = calls[0]
    assert request["http_method"] == "POST"
    assert request["url"] == GATEWAY_URL
    assert request["timeout_s"] == gc.GATEWAY_TIMEOUT_SECONDS
    assert request["headers"] == {
        "Authorization": f"Bearer {M2M_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Galaxy-Caller-Token": USER_TOKEN,
        "X-Correlation-Id": CORRELATION,
        "Mcp-Session-Id": SESSION_ID,
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    assert request["payload"] == {
        "jsonrpc": "2.0",
        "id": request["payload"]["id"],
        "method": "tools/call",
        "params": {
            "name": "listProductSpecification",
            "arguments": {"lifecycleStatus": "active"},
        },
    }
    # The caller token travels only in its header: never in the JSON-RPC body.
    raw_body = request["body"].decode("utf-8")
    assert USER_TOKEN not in raw_body
    assert M2M_TOKEN not in raw_body
    # Discovery requests never carry the caller token either.
    for earlier in gateway.calls("initialize") + gateway.calls(
        "notifications/initialized"
    ):
        assert "X-Galaxy-Caller-Token" not in earlier["headers"]
        assert USER_TOKEN not in earlier["body"].decode("utf-8")


def test_gateway_client__side_effecting_tool_call_adds_idempotency_header_only() -> (
    None
):
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_result(
        "updateProductSpecification",
        {"content": [{"type": "text", "text": '{"id": "ps-1"}'}]},
    )
    gateway.script_result(
        "listProductSpecification",
        {"content": [{"type": "text", "text": '{"items": []}'}]},
    )
    client = _client(gc, gateway)

    read_result = client.call_tool(
        "listProductSpecification",
        {"limit": 5},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    write_result = client.call_tool(
        "updateProductSpecification",
        {"id": "ps-1", "lifecycleStatus": "active"},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        idempotency_key=IDEMPOTENCY_KEY,
        component="product-catalog",
    )

    assert read_result.text == '{"items": []}'
    assert write_result.text == '{"id": "ps-1"}'

    calls = gateway.calls("tools/call")
    assert len(calls) == 2
    read_call, write_call = calls
    assert "X-Galaxy-Idempotency-Key" not in read_call["headers"]
    assert write_call["headers"].pop("X-Galaxy-Idempotency-Key") == IDEMPOTENCY_KEY
    assert read_call["headers"] == write_call["headers"]
    assert IDEMPOTENCY_KEY not in read_call["body"].decode("utf-8")
    assert IDEMPOTENCY_KEY not in write_call["body"].decode("utf-8")


def test_gateway_client__mcp_session_is_initialized_once_and_reused() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)

    client.call_tool(
        "listProductSpecification",
        {"limit": 1},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    client.call_tool(
        "listProductSpecification",
        {"limit": 2},
        caller_token=USER_TOKEN,
        correlation_id="corr-124",
        component="product-catalog",
    )

    assert len(gateway.calls("initialize")) == 1
    assert len(gateway.calls("notifications/initialized")) == 1
    calls = gateway.calls("tools/call")
    assert len(calls) == 2
    assert calls[0]["headers"]["Mcp-Session-Id"] == SESSION_ID
    assert calls[1]["headers"]["Mcp-Session-Id"] == SESSION_ID
    assert calls[1]["headers"]["X-Correlation-Id"] == "corr-124"


def test_gateway_client__stateless_gateway_without_a_session_header_is_supported() -> (
    None
):
    gc = _gc()
    gateway = FakeGateway(gc, session_id=None)
    client = _client(gc, gateway)
    result = client.call_tool(
        "listProductSpecification",
        {},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    assert result.text == '{"ok": true}'
    call = gateway.calls("tools/call")[0]
    assert "Mcp-Session-Id" not in call["headers"]


def test_gateway_client__sse_response_body_is_parsed() -> None:
    gc = _gc()
    gateway = FakeGateway(gc, sse=True)
    gateway.script_result(
        "listProductSpecification",
        {"content": [{"type": "text", "text": '{"items": [{"id": "ps-2"}]}'}]},
        sse=True,
    )
    client = _client(gc, gateway)
    result = client.call_tool(
        "listProductSpecification",
        {"lifecycleStatus": "active"},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    assert result.text == '{"items": [{"id": "ps-2"}]}'
    assert len(gateway.calls("tools/list")) == 0
    assert (
        gateway.requests[0]["headers"]["Accept"]
        == "application/json, text/event-stream"
    )


# ---------------------------------------------------------------------------
# JSON-RPC error -> typed tool error for every category
# ---------------------------------------------------------------------------

ERROR_CASES: list[dict[str, Any]] = [
    {
        "category": "validation_error",
        "rpc_error": {
            "code": -32602,
            "message": "Invalid value for limit",
            "data": {
                "component": "product-catalog",
                "category": "validation_error",
                "reason": "InvalidValue",
                "field": "limit",
            },
        },
        "component": "product-catalog",
        "reason": "InvalidValue",
        "field": "limit",
    },
    {
        "category": "unauthenticated",
        "rpc_error": {
            "code": -32001,
            "message": "unauthenticated",
            "data": {"component": "product-catalog", "category": "unauthenticated"},
        },
        "component": "product-catalog",
        "reason": None,
        "field": None,
    },
    {
        "category": "authorization_denied",
        "rpc_error": {
            "code": -32003,
            "message": "denied",
            "data": {
                "component": "product-catalog",
                "category": "authorization_denied",
                "reason": "manageProductSpecification",
                "field": "ignored-when-reason-only",
            },
        },
        "component": "product-catalog",
        "reason": "manageProductSpecification",
        "field": "ignored-when-reason-only",
    },
    {
        "category": "not_found",
        "rpc_error": {
            "code": -32004,
            "message": "not found",
            "data": {
                "component": "product-catalog",
                "category": "not_found",
                "reason": "ProductSpecificationNotFound",
            },
        },
        "component": "product-catalog",
        "reason": "ProductSpecificationNotFound",
        "field": None,
    },
    {
        "category": "state_conflict",
        "rpc_error": {
            "code": -32009,
            "message": "conflict",
            "data": {
                "component": "product-catalog",
                "category": "state_conflict",
                "reason": "StateConflict",
            },
        },
        "component": "product-catalog",
        "reason": "StateConflict",
        "field": None,
    },
    {
        "category": "unavailable",
        "rpc_error": {
            "code": -32013,
            "message": "unavailable",
            "data": {"component": "product-catalog", "category": "unavailable"},
        },
        "component": "product-catalog",
        "reason": None,
        "field": None,
    },
    {
        "category": "timeout",
        "rpc_error": {
            "code": -32014,
            "message": "timeout",
            "data": {"component": "product-catalog", "category": "timeout"},
        },
        "component": "product-catalog",
        "reason": None,
        "field": None,
    },
    {
        "category": "internal",
        "rpc_error": {
            "code": -32603,
            "message": "internal error",
            "data": {"component": "product-catalog", "category": "internal"},
        },
        "component": "product-catalog",
        "reason": None,
        "field": None,
    },
]


@pytest.mark.parametrize(
    "case", ERROR_CASES, ids=[case["category"] for case in ERROR_CASES]
)
def test_gateway_client__jsonrpc_error_maps_to_a_typed_tool_error(
    case: dict[str, Any],
) -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_error("listProductSpecification", case["rpc_error"])
    client = _client(gc, gateway)

    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {"limit": 0},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )

    err = caught.value
    assert isinstance(err, Exception)
    assert err.category == case["category"]
    assert err.component == case["component"]
    assert err.message == f"{case['component']}: {case['category']}"
    expected_data: dict[str, Any] = {
        "component": case["component"],
        "category": case["category"],
    }
    if case["reason"] is not None:
        expected_data["reason"] = case["reason"]
    if case["field"] is not None:
        expected_data["field"] = case["field"]
    assert err.data == expected_data
    assert str(err) == err.message
    assert err.as_tool_result() == {
        "error": {"message": err.message, "data": expected_data}
    }


def test_gateway_client__guard_no_acting_user_refusal_is_a_typed_tool_error() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_error(
        "updateProductSpecification",
        {
            "code": -32001,
            "message": "unauthorized: no acting user",
            "data": {"category": "no_acting_user"},
        },
        status=401,
    )
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "updateProductSpecification",
            {"id": "ps-1", "lifecycleStatus": "active"},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            idempotency_key=IDEMPOTENCY_KEY,
            component="product-catalog",
        )
    err = caught.value
    assert err.category == "no_acting_user"
    assert err.component == "product-catalog"
    assert err.message == "product-catalog: no_acting_user"
    assert err.data == {"component": "product-catalog", "category": "no_acting_user"}
    assert err.tool == "updateProductSpecification"


def test_gateway_client__unknown_tool_error_names_the_unknown_tool() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_error(
        "deleteProductSpecification",
        {"code": -32601, "message": "Unknown tool: deleteProductSpecification"},
    )
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "deleteProductSpecification",
            {"id": "ps-1"},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
        )
    err = caught.value
    assert err.category == "unknown_tool"
    assert err.tool == "deleteProductSpecification"
    assert err.component == "gateway"
    assert err.message == "gateway: unknown_tool"
    assert err.data == {"component": "gateway", "category": "unknown_tool"}


def test_gateway_client__guard_invalid_request_refusal_maps_to_invalid_request() -> (
    None
):
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_error(
        "listProductSpecification",
        {
            "code": -32000,
            "message": "bad header",
            "data": {"category": "invalid_request"},
        },
        status=400,
    )
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    err = caught.value
    assert err.category == "invalid_request"
    assert err.component == "product-catalog"
    assert err.message == "product-catalog: invalid_request"


def test_gateway_client__raw_gateway_detail_never_reaches_the_tool_error() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_error(
        "listProductSpecification",
        {
            "code": -32013,
            "message": (
                "upstream https://internal.example:8443/secret arn:aws:secretsmanager:"
                "us-east-2:1:secret:x Traceback (most recent call last)"
            ),
            "data": {
                "component": "product-catalog",
                "category": "unavailable",
                "reason": "bad\x00reason\n" + "x" * 400,
                "field": "  ",
            },
        },
    )
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    err = caught.value
    assert err.message == "product-catalog: unavailable"
    assert "internal.example" not in str(err)
    assert "arn:aws" not in str(err)
    assert "Traceback" not in str(err)
    assert "upstream" not in str(err)
    assert err.reason is not None
    assert len(err.reason) == 300
    assert "\x00" not in err.reason and "\n" not in err.reason
    assert err.field is None
    assert err.data == {
        "component": "product-catalog",
        "category": "unavailable",
        "reason": err.reason,
    }


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (400, "invalid_request"),
        (401, "unauthenticated"),
        (403, "unauthenticated"),
        (404, "not_found"),
        (409, "state_conflict"),
        (429, "unavailable"),
        (500, "internal"),
        (502, "internal"),
        (503, "unavailable"),
        (504, "timeout"),
        (418, "internal"),
    ],
)
def test_gateway_client__http_status_without_a_jsonrpc_error_maps_to_a_category(
    status: int, category: str
) -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_http("listProductSpecification", status, "<html>upstream</html>")
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    err = caught.value
    assert err.category == category
    assert err.component == "product-catalog"
    assert err.message == f"product-catalog: {category}"
    assert "<html>" not in str(err)


def test_gateway_client__transport_timeout_and_connection_failure_map_to_categories() -> (
    None
):
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)

    gateway.script_raise(
        "listProductSpecification", gc.GatewayTimeoutError("timed out")
    )
    with pytest.raises(gateway_client.ToolError) as timeout_err:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert timeout_err.value.category == "timeout"
    assert timeout_err.value.message == "product-catalog: timeout"
    assert "timed out" not in str(timeout_err.value)

    gateway.script_raise(
        "listProductSpecification", gc.GatewayConnectionError("connection refused")
    )
    with pytest.raises(gateway_client.ToolError) as conn_err:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert conn_err.value.category == "unavailable"
    assert conn_err.value.message == "product-catalog: unavailable"

    gateway.script_raise("listProductSpecification", RuntimeError("boom"))
    with pytest.raises(gateway_client.ToolError) as other_err:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert other_err.value.category == "unavailable"
    assert "boom" not in str(other_err.value)


# ---------------------------------------------------------------------------
# Input validation at the boundary (no request leaves on bad input)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "field_name"),
    [
        ({"caller_token": "", "correlation_id": CORRELATION}, "caller_token"),
        (
            {"caller_token": USER_TOKEN, "correlation_id": "bad id with space"},
            "correlation_id",
        ),
        ({"caller_token": USER_TOKEN, "correlation_id": "a" * 129}, "correlation_id"),
        (
            {
                "caller_token": USER_TOKEN,
                "correlation_id": CORRELATION,
                "idempotency_key": "bad key",
            },
            "idempotency_key",
        ),
    ],
)
def test_gateway_client__malformed_call_input_is_rejected_before_any_request(
    kwargs: dict[str, Any], field_name: str
) -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool("listProductSpecification", {}, **kwargs)
    err = caught.value
    assert err.category == "invalid_request"
    assert err.field == field_name
    assert err.component == "gateway"
    assert gateway.requests == []


def test_gateway_client__malformed_arguments_and_tool_name_are_rejected() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as bad_name:
        client.call_tool(
            "",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
        )
    assert bad_name.value.category == "invalid_request"
    assert bad_name.value.field == "tool"
    with pytest.raises(gateway_client.ToolError) as bad_args:
        client.call_tool(
            "listProductSpecification",
            ["not", "a", "mapping"],
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
        )
    assert bad_args.value.category == "invalid_request"
    assert bad_args.value.field == "arguments"
    assert gateway.requests == []


def test_gateway_client__malformed_tools_list_correlation_id_is_rejected() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.list_tools(correlation_id="")
    assert caught.value.category == "invalid_request"
    assert caught.value.field == "correlation_id"
    assert gateway.requests == []


def test_gateway_client__missing_gateway_url_is_a_typed_unavailable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc = _gc()
    monkeypatch.delenv(gc.GATEWAY_URL_ENV, raising=False)
    gateway = FakeGateway(gc)
    client = gc.GatewayMcpClient(
        token_provider=CountingTokenProvider(),
        transport=gateway,
        monotonic=FakeClock(),
    )
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert caught.value.category == "unavailable"
    assert caught.value.field == "gateway_url"
    assert gateway.requests == []


# ---------------------------------------------------------------------------
# tools/list failures and token-free logs
# ---------------------------------------------------------------------------


def test_gateway_client__tools_list_failure_is_a_typed_tool_error() -> None:
    gc = _gc()

    class FailingGateway(FakeGateway):
        """Answers discovery, then fails the ``tools/list`` request with 503."""

        def __call__(
            self,
            http_method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            timeout_s: float,
        ) -> Any:
            payload = json.loads(body.decode("utf-8")) if body else None
            if payload is not None and payload.get("method") == "tools/list":
                self.requests.append(
                    {
                        "http_method": http_method,
                        "url": url,
                        "headers": dict(headers),
                        "body": body,
                        "payload": payload,
                        "timeout_s": timeout_s,
                    }
                )
                return gc.GatewayHttpResponse(status=503, body="", headers={})
            return super().__call__(http_method, url, headers, body, timeout_s)

    failing = FailingGateway(gc)
    client = _client(gc, failing)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.list_tools(correlation_id=CORRELATION)
    err = caught.value
    assert err.category == "unavailable"
    assert err.component == "gateway"
    assert err.message == "gateway: unavailable"
    # A failed discovery is not cached: the next call retries the request.
    with pytest.raises(gateway_client.ToolError):
        client.list_tools(correlation_id=CORRELATION)
    assert len(failing.calls("tools/list")) == 2


def test_gateway_client__malformed_tools_list_payload_is_typed_internal() -> None:
    gc = _gc()
    gateway = FakeGateway(gc, tools=[{"description": "no name"}])
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.list_tools(correlation_id=CORRELATION)
    assert caught.value.category == "internal"
    assert caught.value.component == "gateway"

    gateway_bad = FakeGateway(gc, tools=None)
    gateway_bad.tools = cast(Any, "not-a-list")
    client_bad = _client(gc, gateway_bad)
    with pytest.raises(gateway_client.ToolError) as second:
        client_bad.list_tools(correlation_id=CORRELATION)
    assert second.value.category == "internal"


def test_gateway_client__no_token_session_or_body_appears_in_any_log_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gc = _gc()
    request_body_marker = '{"items": [{"id": "ps-2"}]}'
    gateway = FakeGateway(gc)
    gateway.script_result(
        "listProductSpecification",
        {"content": [{"type": "text", "text": request_body_marker}]},
    )
    gateway.script_error(
        "getProductSpecification",
        {
            "code": -32004,
            "message": "not found",
            "data": {
                "component": "product-catalog",
                "category": "not_found",
                "reason": "ProductSpecificationNotFound",
            },
        },
    )
    gateway.script_error(
        "updateProductSpecification",
        {
            "code": -32001,
            "message": "unauthorized: no acting user",
            "data": {"category": "no_acting_user"},
        },
    )
    client = _client(gc, gateway)

    with caplog.at_level(
        logging.DEBUG, logger="galaxy_sample_agent.runtime.gateway_client"
    ):
        client.list_tools(correlation_id=CORRELATION)
        client.call_tool(
            "listProductSpecification",
            {"limit": 5},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
        for tool_name, args in (
            ("getProductSpecification", {"id": "ps-1"}),
            ("updateProductSpecification", {"id": "ps-1", "lifecycleStatus": "active"}),
        ):
            with pytest.raises(gateway_client.ToolError):
                client.call_tool(
                    tool_name,
                    args,
                    caller_token=USER_TOKEN,
                    correlation_id=CORRELATION,
                    idempotency_key=IDEMPOTENCY_KEY,
                    component="product-catalog",
                )
        with pytest.raises(gateway_client.ToolError):
            client.call_tool(
                "listProductSpecification",
                {},
                caller_token="",
                correlation_id=CORRELATION,
            )

    messages = [record.getMessage() for record in caplog.records]
    assert messages, "expected at least one gateway log record"
    joined = "\n".join(messages)
    assert M2M_TOKEN not in joined
    assert USER_TOKEN not in joined
    assert SESSION_ID not in joined
    assert IDEMPOTENCY_KEY not in joined
    assert request_body_marker not in joined
    assert "product-catalog" in joined
    assert "no_acting_user" in joined
    assert "not_found" in joined
    assert CORRELATION in joined


# ---------------------------------------------------------------------------
# Error-path coverage: default transport, token provider, malformed payloads
# ---------------------------------------------------------------------------


def test_gateway_client__tool_error_rejects_an_unknown_category() -> None:
    with pytest.raises(ValueError):
        gateway_client.ToolError(component="product-catalog", category="not-a-category")


def test_gateway_client__token_provider_failure_is_a_typed_unauthenticated_error() -> (
    None
):
    gc = _gc()
    gateway = FakeGateway(gc)

    class RaisingProvider:
        def __call__(self) -> str:
            raise RuntimeError("M2MTokenError: client secret read failed")

    client = _client(gc, gateway, token_provider=RaisingProvider())
    with pytest.raises(gateway_client.ToolError) as caught:
        client.list_tools(correlation_id=CORRELATION)
    assert caught.value.category == "unauthenticated"
    assert caught.value.component == "gateway"
    assert "M2MTokenError" not in str(caught.value)

    client_empty = _client(gc, gateway, token_provider=lambda: "")
    with pytest.raises(gateway_client.ToolError) as empty_caught:
        client_empty.list_tools(correlation_id=CORRELATION)
    assert empty_caught.value.category == "unauthenticated"


def test_gateway_client__default_transport_maps_timeout_and_connection_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc = _gc()

    def _urlopen_timeout(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(gc.urllib.request, "urlopen", _urlopen_timeout)
    transport = gc._default_transport
    with pytest.raises(gc.GatewayTimeoutError):
        transport("POST", GATEWAY_URL, {}, b"{}", 1.0)

    def _urlopen_connection(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr(gc.urllib.request, "urlopen", _urlopen_connection)
    with pytest.raises(gc.GatewayConnectionError):
        transport("POST", GATEWAY_URL, {}, b"{}", 1.0)

    def _urlopen_urlerror_timeout(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError(TimeoutError("read timed out"))

    monkeypatch.setattr(gc.urllib.request, "urlopen", _urlopen_urlerror_timeout)
    with pytest.raises(gc.GatewayTimeoutError):
        transport("POST", GATEWAY_URL, {}, b"{}", 1.0)

    def _urlopen_oserror(*args: Any, **kwargs: Any) -> Any:
        raise OSError("connection reset")

    monkeypatch.setattr(gc.urllib.request, "urlopen", _urlopen_oserror)
    with pytest.raises(gc.GatewayConnectionError):
        transport("POST", GATEWAY_URL, {}, b"{}", 1.0)


def test_gateway_client__default_transport_keeps_http_error_status_and_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc = _gc()

    class FakeHTTPError(urllib.error.HTTPError):
        def __init__(self, status: int, body: str) -> None:
            headers = email.message.Message()
            headers["Content-Type"] = "application/json"
            super().__init__(GATEWAY_URL, status, "error", headers, None)
            self._body_bytes = body.encode("utf-8")

        def read(self, *args: Any, **kwargs: Any) -> bytes:
            return self._body_bytes

    def _urlopen(*args: Any, **kwargs: Any) -> Any:
        raise FakeHTTPError(503, "<html>upstream</html>")

    monkeypatch.setattr(gc.urllib.request, "urlopen", _urlopen)
    response = gc._default_transport("POST", GATEWAY_URL, {}, b"{}", 1.0)
    assert response.status == 503
    assert response.body == "<html>upstream</html>"
    assert response.headers["content-type"] == "application/json"

    def _urlopen_rpc_error(*args: Any, **kwargs: Any) -> Any:
        raise FakeHTTPError(
            400,
            '{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"bad",'
            '"data":{"component":"product-catalog","category":"validation_error",'
            '"reason":"InvalidValue","field":"limit"}}}',
        )

    monkeypatch.setattr(gc.urllib.request, "urlopen", _urlopen_rpc_error)
    gateway_client_instance = gc.GatewayMcpClient(
        gateway_url=GATEWAY_URL,
        token_provider=CountingTokenProvider(),
        transport=gc._default_transport,
        monotonic=FakeClock(),
    )
    with pytest.raises(gateway_client.ToolError) as caught:
        gateway_client_instance.call_tool(
            "listProductSpecification",
            {"limit": 0},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert caught.value.category == "validation_error"
    assert caught.value.field == "limit"


def test_gateway_client__non_jsonrpc_response_body_is_a_typed_internal_error() -> None:
    gc = _gc()

    class NotJsonGateway(FakeGateway):
        def __call__(
            self,
            http_method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            timeout_s: float,
        ) -> Any:
            payload: Any = json.loads(body.decode("utf-8")) if body else None
            if isinstance(payload, dict) and payload.get("method") == "tools/call":
                return gc.GatewayHttpResponse(
                    status=200, body="<html>not json</html>", headers={}
                )
            return super().__call__(http_method, url, headers, body, timeout_s)

    client = _client(gc, NotJsonGateway(gc))
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert caught.value.category == "internal"
    assert caught.value.component == "product-catalog"


def test_gateway_client__sse_body_with_malformed_events_still_parses_the_response() -> (
    None
):
    gc = _gc()

    class MixedSseGateway(FakeGateway):
        def __call__(
            self,
            http_method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes,
            timeout_s: float,
        ) -> Any:
            payload: Any = json.loads(body.decode("utf-8")) if body else None
            if isinstance(payload, dict) and payload.get("method") == "tools/call":
                self.requests.append({"headers": dict(headers), "payload": payload})
                good = {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"content": [{"type": "text", "text": "ok"}]},
                }
                sse_body = (
                    "event: message\n"
                    "data: \n\n"
                    "event: message\n"
                    "data: not-json\n\n"
                    "event: message\n"
                    f"data: {json.dumps(good)}\n\n"
                )
                return gc.GatewayHttpResponse(
                    status=200,
                    body=sse_body,
                    headers={"content-type": "text/event-stream"},
                )
            return super().__call__(http_method, url, headers, body, timeout_s)

    client = _client(gc, MixedSseGateway(gc))
    result = client.call_tool(
        "listProductSpecification",
        {},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    assert result.text == "ok"


def test_gateway_client__malformed_tool_result_content_is_typed_internal() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_result(
        "listProductSpecification",
        {"content": "not-a-content-list", "isError": True},
    )
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert caught.value.category == "internal"
    assert caught.value.component == "product-catalog"


def test_gateway_client__structured_content_and_is_error_flag_are_preserved() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_result(
        "listProductSpecification",
        {
            "content": [
                {"type": "text", "text": "first"},
                {"type": "image", "data": "ignored"},
                {"type": "text", "text": "second"},
            ],
            "structuredContent": {"items": []},
            "isError": False,
        },
    )
    client = _client(gc, gateway)
    result = client.call_tool(
        "listProductSpecification",
        {},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    assert result.text == "firstsecond"
    assert result.structured_content == {"items": []}
    assert result.is_error is False


def test_gateway_client__tools_list_tolerates_missing_description_and_schema() -> None:
    gc = _gc()
    tools: Any = [
        {"name": "listProductSpecification"},
        "not-a-mapping",
    ]
    gateway = FakeGateway(gc, tools=tools[:1])
    client = _client(gc, gateway)
    listed = client.list_tools(correlation_id=CORRELATION)
    assert len(listed) == 1
    assert listed[0].name == "listProductSpecification"
    assert listed[0].description == ""
    assert listed[0].input_schema == {"type": "object", "properties": {}}

    gateway_bad = FakeGateway(gc, tools=tools)
    client_bad = _client(gc, gateway_bad)
    with pytest.raises(gateway_client.ToolError) as caught:
        client_bad.list_tools(correlation_id=CORRELATION)
    assert caught.value.category == "internal"


def test_gateway_client__unknown_jsonrpc_code_falls_back_to_internal() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    gateway.script_error(
        "listProductSpecification",
        {
            "code": -31999,
            "message": "something unexpected",
            "data": {"category": "mystery"},
        },
    )
    client = _client(gc, gateway)
    with pytest.raises(gateway_client.ToolError) as caught:
        client.call_tool(
            "listProductSpecification",
            {},
            caller_token=USER_TOKEN,
            correlation_id=CORRELATION,
            component="product-catalog",
        )
    assert caught.value.category == "internal"
    assert "mystery" not in str(caught.value)


def test_gateway_client__reset_session_reinitializes_the_mcp_session() -> None:
    gc = _gc()
    gateway = FakeGateway(gc)
    client = _client(gc, gateway)
    client.call_tool(
        "listProductSpecification",
        {},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    client.reset_session()
    client.call_tool(
        "listProductSpecification",
        {},
        caller_token=USER_TOKEN,
        correlation_id=CORRELATION,
        component="product-catalog",
    )
    assert len(gateway.calls("initialize")) == 2


def test_gateway_client__process_default_client_is_a_singleton_and_resets() -> None:
    gc = _gc()
    gc.reset_gateway_client()
    first = gc.get_gateway_client()
    second = gc.get_gateway_client()
    assert isinstance(first, gc.GatewayMcpClient)
    assert first is second
    gc.reset_gateway_client()
    assert gc.get_gateway_client() is not first
    gc.reset_gateway_client()
