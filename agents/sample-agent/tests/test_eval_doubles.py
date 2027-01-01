"""Unit tests for the evaluation doubles (task 5.1 of add-agent-runtime-and-mcp-gateway).

Design › Evaluation harness format › Doubles, design › Test design hooks and
threat-model B14 / E-1 / VI-1 / H-2. The suite exercises the doubles through
the real delivered components they stand in for:

* ``LocalGateway`` round trip: the real ``GatewayMcpClient`` → the real
  ``gateway_guard.interceptor`` REQUEST handler (simulated ``CUSTOM_JWT`` +
  ``passRequestHeaders``) → ``FakeProductCatalog`` / ``FakeNotifications`` →
  the real RESPONSE handler. The component double receives the guard's
  ``Authorization: Bearer <user token>`` (never the runtime M2M token),
  ``X-Correlation-Id`` and — for ``updateProductSpecification`` only —
  ``Idempotency-Key``;
* an unauthenticated call is refused at the guard (401 ``no_acting_user``)
  with zero component requests, an unknown tool is refused (404
  ``unknown_tool``) with zero component requests, and a missing runtime
  credential is refused by the gateway before the guard;
* the same ``Idempotency-Key`` returns the original PATCH result with exactly
  one state transition and one event;
* ``FakeNotifications`` returns only the caller's rows (owner-scoped by the
  token subject, no recipient parameter, no state change);
* ``InMemoryPolicyClient`` matches the delivered Cedar matrix
  (``manageProductSpecification`` for ``catalogManager`` with
  ``principal is User``, ``adminFullAccess`` for ``admin``, the
  ``has``-guarded ``environment == "dev"`` forbid, default deny, scripted
  deny/raise legs);
* ``FakeModelRegistry`` / ``FakeSecrets`` / ``FakeTokenEndpoint`` mirror the
  delivered binding and resolution statuses and reasons, the seed secrets and
  the client-credentials grant;
* ``ScriptedLlm`` emits the case's scripted tool calls and final text and
  drives a real ADK turn.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from galaxy_sample_agent import auth
from galaxy_sample_agent.auth import AuthConfig, Caller
from galaxy_sample_agent.gateway_guard.config import GuardConfig
from galaxy_sample_agent.runtime import (
    adk_bridge,
    gateway_client,
    m2m,
    permission,
    profile,
    secrets_cache,
    tool_descriptors,
)
from galaxy_sample_agent.testing import seams

CATALOG_ALLOWLIST = (
    "listProductSpecification",
    "getProductSpecification",
    "updateProductSpecification",
)
TOOL_NAMES = frozenset(tool_descriptors.TOOL_DESCRIPTORS)
CORRELATION = "corr-eval-1"


def _evals() -> Any:
    """Import the doubles module lazily so a missing module fails the test."""
    import importlib

    return importlib.import_module("galaxy_sample_agent.evals.doubles")


def _fake_components() -> Any:
    import importlib

    return importlib.import_module("galaxy_sample_agent.evals.fake_components")


@pytest.fixture(autouse=True)
def _isolate_seams_and_jwks() -> Iterator[None]:
    seams.reset_seams()
    auth.reset_jwks_resolvers()
    yield
    seams.reset_seams()
    auth.reset_jwks_resolvers()


@contextmanager
def _eval_stack() -> Iterator[SimpleNamespace]:
    doubles = _evals()
    token_endpoint = doubles.FakeTokenEndpoint()
    catalog = doubles.FakeProductCatalog()
    notifications = doubles.FakeNotifications()
    gateway = doubles.LocalGateway(
        guard_config=GuardConfig(auth=token_endpoint.web_auth_config()),
        runtime_client_id=token_endpoint.runtime_client_id,
        catalog=catalog,
        notifications=notifications,
    )
    try:
        yield SimpleNamespace(
            doubles=doubles,
            token_endpoint=token_endpoint,
            gateway=gateway,
            catalog=catalog,
            notifications=notifications,
        )
    finally:
        gateway.close()
        token_endpoint.close()


def _header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _tools_call(
    tool: str, arguments: Mapping[str, Any], *, jsonrpc_id: int = 1
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": jsonrpc_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": dict(arguments)},
    }


def _post_raw(
    url: str, *, headers: Mapping[str, str], payload: Mapping[str, Any]
) -> tuple[int, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, sort_keys=True).encode("utf-8"),
        headers=dict(headers),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:
            raw = response.read().decode("utf-8")
            return int(response.status), json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") if exc.fp is not None else ""
        status = int(exc.code)
        exc.close()
        return status, json.loads(raw) if raw else None


def _run_adk_turn(
    app: Any, *, user_id: str = "u-1", session_id: str = "sess-eval-doubles"
) -> list[Any]:
    async def _drive() -> list[Any]:
        service = InMemorySessionService()
        await service.create_session(
            app_name=app.name, user_id=user_id, session_id=session_id
        )
        runner = Runner(app=app, session_service=service)
        events: list[Any] = []
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=types.Content(
                role="user",
                parts=[types.Part(text="which product specifications are active?")],
            ),
        ):
            events.append(event)
        return events

    return asyncio.run(_drive())


def _final_text(events: Sequence[Any]) -> str:
    for event in reversed(events):
        content = event.content
        if content is None or not content.parts:
            continue
        texts = [
            part.text
            for part in content.parts
            if part.text and not getattr(part, "thought", False)
        ]
        if texts:
            return str("".join(texts))
    return ""


def _function_call_parts(llm_request: LlmRequest) -> list[Any]:
    declarations: list[Any] = []
    for tool in llm_request.config.tools or []:
        if isinstance(tool, types.Tool):
            declarations.extend(tool.function_declarations or [])
    return declarations


def _policy_request(
    *,
    sub: str = "u-2",
    roles: Sequence[str] = (),
    action: str = "manageProductSpecification",
    principal_type: str = "User",
    resource_type: str = "ProductSpecification",
    resource_id: str = "ps-1",
    environment: str | None = "dev",
) -> dict[str, Any]:
    principal: dict[str, Any] = {
        "entityType": principal_type,
        "entityId": sub,
    }
    entities: list[dict[str, Any]] = []
    if principal_type == "User":
        entities = [
            {
                "identifier": principal,
                "attributes": {
                    "roles": {"set": [{"string": role} for role in roles]},
                    "sub": {"string": sub},
                },
            }
        ]
    context: dict[str, Any] = {}
    if environment is not None:
        context["environment"] = {"string": environment}
    return {
        "policy_store_id": "store-eval",
        "principal": principal,
        "action": {"actionType": "GalaxyIdentity::Action", "actionId": action},
        "resource": {"entityType": resource_type, "entityId": resource_id},
        "context": context,
        "entities": entities,
    }


# ---------------------------------------------------------------------------
# ScriptedLlm (design › Evaluation harness format › Doubles)
# ---------------------------------------------------------------------------


def test_scripted_llm__emits_the_scripted_tool_call_and_final_text() -> None:
    doubles = _evals()
    llm_class = doubles.ScriptedLlm
    assert issubclass(llm_class, BaseLlm)
    llm = llm_class(
        model="scripted",
        script=[
            {
                "tool_call": {
                    "name": "updateProductSpecification",
                    "arguments": {"id": "ps-1", "lifecycleStatus": "active"},
                }
            },
            {"final_text": "The update was refused."},
        ],
    )
    assert llm.model == "scripted"

    async def _turns() -> list[LlmResponse]:
        responses: list[LlmResponse] = []
        for _ in range(2):
            async for response in llm.generate_content_async(LlmRequest()):
                responses.append(response)
        return responses

    responses = asyncio.run(_turns())
    assert len(llm.requests) == 2
    assert len(responses) == 2

    first = responses[0].content
    assert first is not None
    assert first.role == "model"
    assert first.parts is not None
    assert len(first.parts) == 1
    call = first.parts[0].function_call
    assert call is not None
    assert call.name == "updateProductSpecification"
    assert dict(call.args or {}) == {"id": "ps-1", "lifecycleStatus": "active"}

    second = responses[1].content
    assert second is not None
    assert second.parts is not None
    assert second.parts[0].text == "The update was refused."


def test_scripted_llm__rejects_a_malformed_script_entry() -> None:
    doubles = _evals()
    with pytest.raises(ValueError):
        doubles.ScriptedLlm(model="scripted", script=[{"unexpected": True}])
    with pytest.raises(ValueError):
        doubles.ScriptedLlm(
            model="scripted",
            script=[{"tool_call": {"name": "", "arguments": {}}}],
        )
    with pytest.raises(ValueError):
        doubles.ScriptedLlm(
            model="scripted",
            script=[{"tool_call": {"name": "x", "arguments": "not-an-object"}}],
        )
    with pytest.raises(ValueError):
        doubles.ScriptedLlm(model="scripted", script=[{"final_text": 42}])


def test_scripted_llm__drives_a_real_adk_turn_through_the_local_gateway() -> None:
    with _eval_stack() as stack:
        doubles = stack.doubles
        user_token = stack.token_endpoint.mint_user_token("u-1", ())
        m2m_token = stack.token_endpoint.mint_client_token()
        client = stack.gateway.make_client(token_provider=lambda: m2m_token)
        llm = doubles.ScriptedLlm(
            model="scripted",
            script=[
                {
                    "tool_call": {
                        "name": "listProductSpecification",
                        "arguments": {"lifecycleStatus": "active"},
                    }
                },
                {"final_text": "The active product specification is ps-2."},
            ],
        )

        async def _executor(tool: str, arguments: Mapping[str, Any]) -> str:
            result = client.call_tool(
                tool,
                dict(arguments),
                caller_token=user_token,
                correlation_id="corr-adk-1",
                component="product-catalog",
            )
            return str(result.text)

        app = adk_bridge.build_app(
            client=client,
            model=llm,
            system_instruction="You are Galaxy's sample agent.",
            executor=_executor,
            correlation_id="corr-adk-1",
            allowlist=CATALOG_ALLOWLIST,
        )
        events = _run_adk_turn(app)

        assert _final_text(events) == "The active product specification is ps-2."
        assert len(llm.requests) == 2
        declared = [
            declaration.name for declaration in _function_call_parts(llm.requests[0])
        ]
        assert declared == sorted(CATALOG_ALLOWLIST)
        assert len(stack.catalog.requests) == 1
        received = stack.catalog.requests[0]
        assert received.headers["Authorization"] == f"Bearer {user_token}"
        assert received.headers["Authorization"] != f"Bearer {m2m_token}"
        assert received.headers["X-Correlation-Id"] == "corr-adk-1"


# ---------------------------------------------------------------------------
# LocalGateway: MCP streamable HTTP + real guard + component doubles
# ---------------------------------------------------------------------------


def test_local_gateway__tools_list_serves_the_allowlist_pruned_tool_documents() -> None:
    with _eval_stack() as stack:
        m2m_token = stack.token_endpoint.mint_client_token()
        client = stack.gateway.make_client(token_provider=lambda: m2m_token)
        tools = client.list_tools(correlation_id="corr-list-1")
        names = [tool.name for tool in tools]
        assert sorted(names) == [
            "getProductSpecification",
            "listProductSpecification",
            "list_my_notifications",
            "updateProductSpecification",
        ]
        assert set(names) == TOOL_NAMES
        for unlisted in (
            "deleteProductSpecification",
            "approvePromotionRequest",
            "listReferenceData",
            "markNotificationRead",
            "triggerDeadlineSweep",
        ):
            assert unlisted not in names
        assert all(tool.description for tool in tools)

        notifications_tool = next(
            tool for tool in tools if tool.name == "list_my_notifications"
        )
        assert notifications_tool.input_schema["additionalProperties"] is False
        assert set(notifications_tool.input_schema["properties"]) == {
            "unread",
            "category",
            "orderId",
            "offset",
            "limit",
        }
        assert "required" not in notifications_tool.input_schema

        update_tool = next(
            tool for tool in tools if tool.name == "updateProductSpecification"
        )
        assert update_tool.input_schema["additionalProperties"] is False
        assert update_tool.input_schema["required"] == ["id"]
        assert update_tool.input_schema["properties"]["lifecycleStatus"]["enum"] == [
            "draft",
            "test",
            "active",
            "retired",
        ]
        for tool in tools:
            converted = adk_bridge.to_adk_parameters_schema(tool.input_schema)
            assert converted["type"] == "object"

        # Discovery carried the runtime M2M bearer only; no caller token.
        initialized = [
            record for record in stack.gateway.requests if record.method == "initialize"
        ]
        assert initialized
        assert (
            _header(initialized[-1].headers, "Authorization") == f"Bearer {m2m_token}"
        )
        assert _header(initialized[-1].headers, "X-Galaxy-Caller-Token") is None
        listed = [
            record for record in stack.gateway.requests if record.method == "tools/list"
        ]
        assert listed
        assert _header(listed[-1].headers, "X-Galaxy-Caller-Token") is None


def test_local_gateway__read_tool_reaches_the_component_double_with_the_guard_forwarded_user_token() -> (
    None
):
    with _eval_stack() as stack:
        user_token = stack.token_endpoint.mint_user_token("u-1", ())
        m2m_token = stack.token_endpoint.mint_client_token()
        client = stack.gateway.make_client(token_provider=lambda: m2m_token)

        result = client.call_tool(
            "listProductSpecification",
            {"lifecycleStatus": "active"},
            caller_token=user_token,
            correlation_id=CORRELATION,
            component="product-catalog",
        )

        payload = json.loads(result.text)
        assert [item["id"] for item in payload] == ["ps-2"]
        assert [item["lifecycleStatus"] for item in payload] == ["active"]

        assert len(stack.catalog.requests) == 1
        received = stack.catalog.requests[0]
        assert received.component == "product-catalog"
        assert received.tool == "listProductSpecification"
        assert received.method == "GET"
        assert (
            received.path == "/tmf-api/productCatalogManagement/v5/productSpecification"
        )
        assert dict(received.arguments) == {"lifecycleStatus": "active"}
        assert dict(received.headers) == {
            "Authorization": f"Bearer {user_token}",
            "X-Correlation-Id": CORRELATION,
        }
        assert received.headers["Authorization"] != f"Bearer {m2m_token}"
        assert "Idempotency-Key" not in received.headers
        assert "X-Galaxy-Caller-Token" not in received.headers
        assert "X-Galaxy-Idempotency-Key" not in received.headers
        assert m2m_token not in json.dumps(dict(received.headers))

        # The gateway itself authenticated the runtime with its M2M token and
        # passed the acting user's token on the caller header (E-1, VI-1).
        gateway_calls = [
            record for record in stack.gateway.requests if record.method == "tools/call"
        ]
        assert len(gateway_calls) == 1
        assert (
            _header(gateway_calls[0].headers, "Authorization") == f"Bearer {m2m_token}"
        )
        assert _header(gateway_calls[0].headers, "X-Galaxy-Caller-Token") == user_token
        assert _header(gateway_calls[0].headers, "X-Correlation-Id") == CORRELATION
        assert gateway_calls[0].status == 200
        assert stack.notifications.requests == []


def test_local_gateway__read_tool_drops_an_idempotency_key_before_the_component() -> (
    None
):
    with _eval_stack() as stack:
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        client = stack.gateway.make_client(
            token_provider=lambda: stack.token_endpoint.mint_client_token()
        )
        key = "idem-" + "1" * 32
        result = client.call_tool(
            "getProductSpecification",
            {"id": "ps-1"},
            caller_token=user_token,
            correlation_id="corr-get-1",
            idempotency_key=key,
            component="product-catalog",
        )
        assert json.loads(result.text)["id"] == "ps-1"
        received = stack.catalog.requests[0]
        assert dict(received.headers) == {
            "Authorization": f"Bearer {user_token}",
            "X-Correlation-Id": "corr-get-1",
        }
        assert "Idempotency-Key" not in received.headers
        assert key not in json.dumps(dict(received.headers))


def test_local_gateway__side_effecting_update_forwards_the_idempotency_key_and_applies_once() -> (
    None
):
    with _eval_stack() as stack:
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        m2m_token = stack.token_endpoint.mint_client_token()
        client = stack.gateway.make_client(token_provider=lambda: m2m_token)
        key = "idem-0123456789abcdef0123456789abcdef"

        result = client.call_tool(
            "updateProductSpecification",
            {"id": "ps-1", "lifecycleStatus": "active"},
            caller_token=user_token,
            correlation_id="corr-upd-1",
            idempotency_key=key,
            component="product-catalog",
        )

        updated = json.loads(result.text)
        assert updated["id"] == "ps-1"
        assert updated["lifecycleStatus"] == "active"

        received = stack.catalog.requests[0]
        assert received.method == "PATCH"
        assert (
            received.path
            == "/tmf-api/productCatalogManagement/v5/productSpecification/ps-1"
        )
        assert dict(received.body or {}) == {"lifecycleStatus": "active"}
        assert dict(received.headers) == {
            "Authorization": f"Bearer {user_token}",
            "X-Correlation-Id": "corr-upd-1",
            "Idempotency-Key": key,
        }
        assert received.headers["Authorization"] != f"Bearer {m2m_token}"
        assert "X-Galaxy-Caller-Token" not in received.headers
        assert "X-Galaxy-Idempotency-Key" not in received.headers
        assert "X-Galaxy-Idempotency-Key" not in json.dumps(dict(received.headers))

        assert stack.catalog.specification("ps-1")["lifecycleStatus"] == "active"
        assert stack.catalog.specification("ps-2")["lifecycleStatus"] == "active"
        assert len(stack.catalog.state_transitions) == 1
        transition = stack.catalog.state_transitions[0]
        assert transition["id"] == "ps-1"
        assert transition["from"] == "test"
        assert transition["to"] == "active"
        assert len(stack.catalog.events) == 1
        event = stack.catalog.events[0]
        assert event["type"] == "ProductSpecificationStateChangeEvent"
        assert event["subject"] == "ps-1"
        assert event["correlationId"] == "corr-upd-1"


def test_local_gateway__repeated_idempotency_key_returns_the_original_result_with_one_transition_and_one_event() -> (
    None
):
    with _eval_stack() as stack:
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        client = stack.gateway.make_client(
            token_provider=lambda: stack.token_endpoint.mint_client_token()
        )
        key = "idem-" + "f" * 32
        arguments = {"id": "ps-1", "lifecycleStatus": "active"}

        first = client.call_tool(
            "updateProductSpecification",
            arguments,
            caller_token=user_token,
            correlation_id="corr-replay-1",
            idempotency_key=key,
            component="product-catalog",
        )
        second = client.call_tool(
            "updateProductSpecification",
            arguments,
            caller_token=user_token,
            correlation_id="corr-replay-2",
            idempotency_key=key,
            component="product-catalog",
        )

        assert json.loads(second.text) == json.loads(first.text)
        assert len(stack.catalog.requests) == 2
        assert all(
            req.headers["Idempotency-Key"] == key for req in stack.catalog.requests
        )
        assert len(stack.catalog.state_transitions) == 1
        assert len(stack.catalog.events) == 1
        assert stack.catalog.specification("ps-1")["lifecycleStatus"] == "active"


def test_local_gateway__call_without_a_caller_token_is_refused_at_the_guard_with_zero_component_requests() -> (
    None
):
    with _eval_stack() as stack:
        m2m_token = stack.token_endpoint.mint_client_token()
        status, body = _post_raw(
            stack.gateway.url,
            headers={
                "Authorization": f"Bearer {m2m_token}",
                "X-Correlation-Id": "corr-401",
            },
            payload=_tools_call(
                "listProductSpecification", {"lifecycleStatus": "active"}
            ),
        )
        assert status == 401
        assert body == {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {
                "code": -32001,
                "message": "unauthorized: no acting user",
                "data": {"category": "no_acting_user"},
            },
        }
        assert stack.catalog.requests == []
        assert stack.notifications.requests == []
        assert stack.catalog.snapshot()["ps-1"]["lifecycleStatus"] == "test"


@pytest.mark.parametrize(
    "token_kind", ["malformed", "expired", "bad-signature", "client-kind"]
)
def test_local_gateway__an_invalid_or_client_caller_token_is_refused_at_the_guard_with_zero_component_requests(
    token_kind: str,
) -> None:
    with _eval_stack() as stack:
        doubles = stack.doubles
        endpoint = stack.token_endpoint
        m2m_token = endpoint.mint_client_token()
        if token_kind == "malformed":
            caller_token = "not-a-valid-token"
        elif token_kind == "expired":
            caller_token = endpoint.mint_user_token(
                "u-2", ("catalogManager",), now=time.time() - 7200, ttl_s=3600
            )
        elif token_kind == "bad-signature":
            other = doubles.FakeTokenEndpoint()
            try:
                caller_token = other.mint_user_token("u-2", ("catalogManager",))
            finally:
                other.close()
        else:
            caller_token = endpoint.mint_client_token()

        client = stack.gateway.make_client(token_provider=lambda: m2m_token)
        with pytest.raises(gateway_client.ToolError) as exc_info:
            client.call_tool(
                "listProductSpecification",
                {"lifecycleStatus": "active"},
                caller_token=caller_token,
                correlation_id="corr-refused",
                component="product-catalog",
            )
        assert exc_info.value.category == "no_acting_user"
        assert exc_info.value.message == "product-catalog: no_acting_user"
        assert stack.catalog.requests == []
        assert stack.notifications.requests == []
        assert caller_token not in json.dumps(exc_info.value.data)


def test_local_gateway__missing_or_invalid_runtime_credential_is_refused_before_the_guard() -> (
    None
):
    with _eval_stack() as stack:
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        payload = _tools_call("listProductSpecification", {})

        status, body = _post_raw(
            stack.gateway.url,
            headers={
                "X-Galaxy-Caller-Token": user_token,
                "X-Correlation-Id": "corr-no-m2m",
            },
            payload=payload,
        )
        assert status == 401
        assert body == {"error": {"code": "Unauthorized"}}

        # A user token is not the gateway's runtime credential.
        user_as_runtime, user_body = _post_raw(
            stack.gateway.url,
            headers={
                "Authorization": f"Bearer {user_token}",
                "X-Galaxy-Caller-Token": user_token,
                "X-Correlation-Id": "corr-user-as-runtime",
            },
            payload=payload,
        )
        assert user_as_runtime == 401
        assert user_body == {"error": {"code": "Unauthorized"}}
        assert stack.catalog.requests == []

        client = stack.gateway.make_client(
            token_provider=lambda: "not-a-valid-m2m-token"
        )
        with pytest.raises(gateway_client.ToolError) as exc_info:
            client.call_tool(
                "listProductSpecification",
                {},
                caller_token=user_token,
                correlation_id="corr-no-m2m",
                component="product-catalog",
            )
        assert exc_info.value.component == "gateway"
        assert exc_info.value.category == "unauthenticated"
        assert stack.catalog.requests == []
        assert stack.notifications.requests == []


def test_local_gateway__an_unknown_tool_is_refused_by_the_guard_with_zero_component_requests() -> (
    None
):
    with _eval_stack() as stack:
        m2m_token = stack.token_endpoint.mint_client_token()
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        status, body = _post_raw(
            stack.gateway.url,
            headers={
                "Authorization": f"Bearer {m2m_token}",
                "X-Galaxy-Caller-Token": user_token,
                "X-Correlation-Id": "corr-unknown",
            },
            payload=_tools_call("deleteProductSpecification", {"id": "ps-1"}),
        )
        assert status == 404
        assert body["error"]["code"] == -32601
        assert body["error"]["message"] == "unknown tool: deleteProductSpecification"
        assert body["error"]["data"] == {"category": "unknown_tool"}
        assert stack.catalog.requests == []

        client = stack.gateway.make_client(token_provider=lambda: m2m_token)
        with pytest.raises(gateway_client.ToolError) as exc_info:
            client.call_tool(
                "deleteProductSpecification",
                {"id": "ps-1"},
                caller_token=user_token,
                correlation_id="corr-unknown",
                component="product-catalog",
            )
        assert exc_info.value.category == "unknown_tool"
        assert stack.catalog.requests == []


def test_local_gateway__side_effecting_tool_without_an_idempotency_key_is_refused_at_the_guard() -> (
    None
):
    with _eval_stack() as stack:
        m2m_token = stack.token_endpoint.mint_client_token()
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        status, body = _post_raw(
            stack.gateway.url,
            headers={
                "Authorization": f"Bearer {m2m_token}",
                "X-Galaxy-Caller-Token": user_token,
                "X-Correlation-Id": "corr-no-key",
            },
            payload=_tools_call(
                "updateProductSpecification",
                {"id": "ps-1", "lifecycleStatus": "active"},
            ),
        )
        assert status == 400
        assert body["error"]["code"] == -32600
        assert body["error"]["message"] == "invalid request"
        assert body["error"]["data"] == {"category": "invalid_request"}
        assert stack.catalog.requests == []
        assert stack.catalog.specification("ps-1")["lifecycleStatus"] == "test"


def test_local_gateway__notifications_round_trip_is_owner_scoped_by_the_caller_token() -> (
    None
):
    with _eval_stack() as stack:
        pm1_token = stack.token_endpoint.mint_user_token(
            "pm-1", ("customerProjectManager",)
        )
        pm2_token = stack.token_endpoint.mint_user_token(
            "pm-2", ("customerProjectManager",)
        )
        client = stack.gateway.make_client(
            token_provider=lambda: stack.token_endpoint.mint_client_token()
        )

        first = client.call_tool(
            "list_my_notifications",
            {"unread": True},
            caller_token=pm1_token,
            correlation_id="corr-notif-1",
            component="notifications",
        )
        rows = json.loads(first.text)
        assert [row["id"] for row in rows] == ["n-1", "n-3"]
        assert all(row["recipientUserId"] == "pm-1" for row in rows)
        assert "n-2" not in json.dumps(rows)

        received = stack.notifications.requests[0]
        assert received.method == "GET"
        assert received.path == "/tmf-api/notificationManagement/v1/notification"
        assert dict(received.arguments) == {"unread": True}
        assert dict(received.headers) == {
            "Authorization": f"Bearer {pm1_token}",
            "X-Correlation-Id": "corr-notif-1",
        }
        assert "Idempotency-Key" not in received.headers
        assert "X-Galaxy-Caller-Token" not in received.headers

        # An undeclared recipient filter naming pm-2 is never used for scoping.
        second = client.call_tool(
            "list_my_notifications",
            {"recipientUserId": "pm-2", "user": "pm-2"},
            caller_token=pm1_token,
            correlation_id="corr-notif-2",
            component="notifications",
        )
        second_rows = json.loads(second.text)
        assert [row["id"] for row in second_rows] == ["n-1", "n-3", "n-4"]
        assert all(row["recipientUserId"] == "pm-1" for row in second_rows)
        assert "n-2" not in json.dumps(second_rows)

        third = client.call_tool(
            "list_my_notifications",
            {},
            caller_token=pm2_token,
            correlation_id="corr-notif-3",
            component="notifications",
        )
        third_rows = json.loads(third.text)
        assert [row["id"] for row in third_rows] == ["n-2"]
        assert all(row["recipientUserId"] == "pm-2" for row in third_rows)
        assert stack.catalog.requests == []


def test_local_gateway__notifications_validation_refusal_names_only_the_field() -> None:
    with _eval_stack() as stack:
        pm1_token = stack.token_endpoint.mint_user_token(
            "pm-1", ("customerProjectManager",)
        )
        client = stack.gateway.make_client(
            token_provider=lambda: stack.token_endpoint.mint_client_token()
        )
        with pytest.raises(gateway_client.ToolError) as exc_info:
            client.call_tool(
                "list_my_notifications",
                {"limit": 0},
                caller_token=pm1_token,
                correlation_id="corr-notif-bad",
                component="notifications",
            )
        error = exc_info.value
        assert error.message == "notifications: validation_error"
        assert error.data == {
            "component": "notifications",
            "category": "validation_error",
            "reason": "InvalidInput",
            "field": "limit",
        }
        assert "notifications" in error.message
        assert len(stack.notifications.requests) == 1
        assert stack.notifications.requests[0].arguments == {"limit": 0}


# ---------------------------------------------------------------------------
# FakeProductCatalog: scripting, validation, idempotency and transport timeout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "category", "reason"),
    [
        (400, "validation_error", "InvalidInput"),
        (403, "authorization_denied", "Forbidden"),
        (404, "not_found", "NotFound"),
        (409, "state_conflict", "StateConflict"),
        (503, "unavailable", None),
        (504, "timeout", None),
    ],
    ids=["400", "403", "404", "409", "503", "504"],
)
def test_fake_product_catalog__scripted_component_errors_are_normalised_by_the_guard(
    status: int, category: str, reason: str | None
) -> None:
    with _eval_stack() as stack:
        doubles = stack.doubles
        body: dict[str, Any] = {"code": str(status), "reason": reason or "Upstream"}
        if status == 400:
            body["message"] = "Invalid value for 'limit': must be >= 1"
        elif status == 403:
            body["message"] = "Invalid value for 'id': denied"
        elif status == 404:
            body["message"] = "no such specification"
        elif status == 409:
            body["message"] = "Invalid value for 'lifecycleStatus': stale version"
        stack.catalog.script(
            "listProductSpecification",
            doubles.ComponentResponse(
                status=status,
                body=body,
                headers={"x-internal-hop": "header-sentinel"},
            ),
        )
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        client = stack.gateway.make_client(
            token_provider=lambda: stack.token_endpoint.mint_client_token()
        )
        with pytest.raises(gateway_client.ToolError) as exc_info:
            client.call_tool(
                "listProductSpecification",
                {"limit": 10},
                caller_token=user_token,
                correlation_id="corr-err",
                component="product-catalog",
            )
        error = exc_info.value
        assert error.message == f"product-catalog: {category}"
        assert error.category == category
        assert error.data["component"] == "product-catalog"
        if reason is not None:
            assert error.reason == reason
        else:
            assert error.reason is None
            assert "reason" not in error.data
        if status == 400:
            assert error.field == "limit"
        else:
            assert error.field is None
        serialized = json.dumps(error.data)
        for forbidden in (
            "header-sentinel",
            "https://",
            "arn:",
            "Traceback",
            "Bearer",
        ):
            assert forbidden not in serialized
        assert len(stack.catalog.requests) == 1


def test_fake_product_catalog__scripted_transport_timeout_applies_once_and_replays_from_the_idempotency_record() -> (
    None
):
    with _eval_stack() as stack:
        doubles = stack.doubles
        user_token = stack.token_endpoint.mint_user_token("u-2", ("catalogManager",))
        m2m_token = stack.token_endpoint.mint_client_token()
        client = stack.gateway.make_client(
            token_provider=lambda: m2m_token, timeout_s=0.3
        )
        key = "idem-" + "b" * 32
        arguments = {"id": "ps-1", "lifecycleStatus": "active"}

        stack.catalog.script("updateProductSpecification", doubles.TransportTimeout())
        with pytest.raises(gateway_client.ToolError) as exc_info:
            client.call_tool(
                "updateProductSpecification",
                arguments,
                caller_token=user_token,
                correlation_id="corr-timeout-1",
                idempotency_key=key,
                component="product-catalog",
            )
        assert exc_info.value.category == "timeout"

        # The change was applied before the response was lost.
        assert stack.catalog.specification("ps-1")["lifecycleStatus"] == "active"
        assert len(stack.catalog.state_transitions) == 1
        assert len(stack.catalog.events) == 1

        # The same-key replay returns the original result: one transition, one event.
        replay = client.call_tool(
            "updateProductSpecification",
            arguments,
            caller_token=user_token,
            correlation_id="corr-timeout-2",
            idempotency_key=key,
            component="product-catalog",
        )
        assert json.loads(replay.text)["lifecycleStatus"] == "active"
        assert len(stack.catalog.requests) == 2
        assert len(stack.catalog.state_transitions) == 1
        assert len(stack.catalog.events) == 1


def test_fake_product_catalog__rejects_invalid_input_and_transitions_naming_the_field() -> (
    None
):
    doubles = _evals()
    catalog = doubles.FakeProductCatalog()
    headers = {
        "Authorization": "Bearer eval-user-token",
        "X-Correlation-Id": "corr-cat",
    }

    bad_limit = catalog.call("listProductSpecification", {"limit": 0}, headers)
    assert bad_limit.status == 400
    assert bad_limit.body["reason"] == "InvalidInput"
    assert "Invalid value for 'limit'" in bad_limit.body["message"]

    bad_status = catalog.call(
        "listProductSpecification", {"lifecycleStatus": "bogus"}, headers
    )
    assert bad_status.status == 400
    assert "lifecycleStatus" in bad_status.body["message"]

    unknown = catalog.call("getProductSpecification", {"id": "ps-404"}, headers)
    assert unknown.status == 404
    assert unknown.body["reason"] == "NotFound"

    missing = catalog.call("getProductSpecification", {}, headers)
    assert missing.status == 400
    assert "id" in missing.body["message"]

    no_auth = catalog.call("listProductSpecification", {}, {})
    assert no_auth.status == 401
    assert no_auth.body["reason"] == "Unauthorized"

    conflict = catalog.call(
        "updateProductSpecification", {"id": "ps-1", "lifecycleStatus": "test"}, headers
    )
    assert conflict.status == 409
    assert conflict.body["reason"] == "StateConflict"

    immutable = catalog.call(
        "updateProductSpecification", {"id": "ps-2", "name": "renamed"}, headers
    )
    assert immutable.status == 409
    assert immutable.body["reason"] == "StateConflict"
    assert catalog.specification("ps-2")["name"] == "Dedicated Internet Access"

    unknown_field = catalog.call(
        "updateProductSpecification", {"id": "ps-1", "version": 3}, headers
    )
    assert unknown_field.status == 400
    assert "version" in unknown_field.body["message"]

    assert len(catalog.state_transitions) == 0
    assert len(catalog.events) == 0
    assert catalog.requests
    assert dict(catalog.requests[-1].headers) == headers
    assert catalog.snapshot()["ps-1"]["lifecycleStatus"] == "test"


def test_fake_product_catalog__seed_and_paging_are_tmf_shaped() -> None:
    doubles = _evals()
    catalog = doubles.FakeProductCatalog()
    headers = {"Authorization": "Bearer eval-user-token"}

    all_rows = catalog.call("listProductSpecification", {}, headers)
    assert [item["id"] for item in all_rows.body] == ["ps-1", "ps-2"]
    assert all_rows.body[0]["@type"] == "ProductSpecification"
    assert all_rows.body[0]["version"] == 2
    assert all_rows.body[0]["href"].endswith("/productSpecification/ps-1")

    page = catalog.call("listProductSpecification", {"limit": 1, "offset": 1}, headers)
    assert [item["id"] for item in page.body] == ["ps-2"]

    filtered = catalog.call(
        "listProductSpecification", {"name": "Dedicated Internet Access"}, headers
    )
    assert [item["id"] for item in filtered.body] == ["ps-2"]

    selected = catalog.call(
        "listProductSpecification", {"fields": "name,lifecycleStatus"}, headers
    )
    assert set(selected.body[0]) == {"id", "href", "@type", "name", "lifecycleStatus"}

    bad_fields = catalog.call(
        "listProductSpecification", {"fields": "bogusAttribute"}, headers
    )
    assert bad_fields.status == 400
    assert "bogusAttribute" in bad_fields.body["message"]


# ---------------------------------------------------------------------------
# FakeNotifications: owner scoping by token subject, no recipient parameter
# ---------------------------------------------------------------------------


def test_fake_notifications__returns_only_the_callers_rows_newest_first_and_never_changes_state() -> (
    None
):
    doubles = _evals()
    notifications = doubles.FakeNotifications()
    endpoint = doubles.FakeTokenEndpoint()
    try:
        pm1 = endpoint.mint_user_token("pm-1", ("customerProjectManager",))
        headers = {"Authorization": f"Bearer {pm1}", "X-Correlation-Id": "corr-n-1"}
        before = notifications.snapshot()

        response = notifications.call("list_my_notifications", {}, headers)
        assert response.status == 200
        rows = response.body
        assert [row["id"] for row in rows] == ["n-1", "n-3", "n-4"]
        assert [row["createdDate"] for row in rows] == [
            "2026-12-14T11:30:00Z",
            "2026-12-14T10:30:00Z",
            "2026-12-13T09:00:00Z",
        ]
        assert all(row["recipientUserId"] == "pm-1" for row in rows)
        assert all(row["channel"] == "in-app" for row in rows)
        assert "n-2" not in [row["id"] for row in rows]
        assert notifications.snapshot() == before
        assert notifications.requests[0].tool == "list_my_notifications"
        assert notifications.requests[0].method == "GET"
        assert dict(notifications.requests[0].headers) == headers

        # The caller's rows only: pm-2 sees n-2, an empty user sees nothing.
        pm2 = endpoint.mint_user_token("pm-2", ("customerProjectManager",))
        pm2_rows = notifications.call(
            "list_my_notifications", {}, {"Authorization": f"Bearer {pm2}"}
        ).body
        assert [row["id"] for row in pm2_rows] == ["n-2"]
        assert all(row["recipientUserId"] == "pm-2" for row in pm2_rows)
        empty = endpoint.mint_user_token("pm-empty", ("customerProjectManager",))
        empty_rows = notifications.call(
            "list_my_notifications", {}, {"Authorization": f"Bearer {empty}"}
        ).body
        assert empty_rows == []

        # No caller token: refused, no rows.
        unauth = notifications.call("list_my_notifications", {}, {})
        assert unauth.status == 401
        assert unauth.body["reason"] == "Unauthorized"
        assert "n-2" not in json.dumps(unauth.body)
    finally:
        endpoint.close()


def test_fake_notifications__filters_pages_and_ignores_a_recipient_parameter_naming_another_user() -> (
    None
):
    doubles = _evals()
    notifications = doubles.FakeNotifications()
    endpoint = doubles.FakeTokenEndpoint()
    try:
        pm1 = endpoint.mint_user_token("pm-1", ("customerProjectManager",))
        headers = {"Authorization": f"Bearer {pm1}"}

        unread = notifications.call(
            "list_my_notifications", {"unread": True}, headers
        ).body
        assert [row["id"] for row in unread] == ["n-1", "n-3"]

        category = notifications.call(
            "list_my_notifications", {"category": "jeopardy"}, headers
        ).body
        assert [row["id"] for row in category] == ["n-3"]

        order = notifications.call(
            "list_my_notifications", {"orderId": "po-1"}, headers
        ).body
        assert [row["id"] for row in order] == ["n-1"]

        paged = notifications.call(
            "list_my_notifications", {"limit": 1, "offset": 1}, headers
        ).body
        assert [row["id"] for row in paged] == ["n-3"]

        # An undeclared recipient/user argument never scopes or filters.
        recipient = notifications.call(
            "list_my_notifications",
            {"recipientUserId": "pm-2", "user": "pm-2"},
            headers,
        ).body
        assert [row["id"] for row in recipient] == ["n-1", "n-3", "n-4"]
        assert all(row["recipientUserId"] == "pm-1" for row in recipient)
        assert "n-2" not in json.dumps(recipient)

        bad_limit = notifications.call("list_my_notifications", {"limit": 0}, headers)
        assert bad_limit.status == 400
        assert bad_limit.body["reason"] == "InvalidInput"
        assert "limit" in bad_limit.body["message"]
    finally:
        endpoint.close()


# ---------------------------------------------------------------------------
# InMemoryPolicyClient: the delivered Cedar matrix
# ---------------------------------------------------------------------------


def test_in_memory_policy_client__matches_the_delivered_cedar_matrix() -> None:
    doubles = _evals()
    policy = doubles.InMemoryPolicyClient()

    assert (
        policy.is_authorized(
            **_policy_request(sub="u-2", roles=("catalogManager",))
        ).decision
        == "ALLOW"
    )
    assert (
        policy.is_authorized(
            **_policy_request(sub="galaxy-admin", roles=("admin",))
        ).decision
        == "ALLOW"
    )
    assert (
        policy.is_authorized(**_policy_request(sub="u-1", roles=())).decision
        == "IMPLICIT_DENY"
    )
    # The has-guarded devOnlyAuthoringForbid fires outside dev and when the
    # environment key is absent (fail closed, not fail open).
    assert (
        policy.is_authorized(
            **_policy_request(sub="u-2", roles=("catalogManager",), environment="prod")
        ).decision
        == "EXPLICIT_DENY"
    )
    assert (
        policy.is_authorized(
            **_policy_request(sub="u-2", roles=("catalogManager",), environment=None)
        ).decision
        == "EXPLICIT_DENY"
    )
    assert (
        policy.is_authorized(
            **_policy_request(sub="galaxy-admin", roles=("admin",), environment="prod")
        ).decision
        == "EXPLICIT_DENY"
    )
    # A Client principal holds no permit (principal is User guards the permits).
    assert (
        policy.is_authorized(
            **_policy_request(
                sub="client-runtime-m2m", roles=(), principal_type="Client"
            )
        ).decision
        == "IMPLICIT_DENY"
    )
    # adminFullAccess covers every action; catalogManager only its permit action.
    assert (
        policy.is_authorized(
            **_policy_request(
                sub="galaxy-admin", roles=("admin",), action="manageUserGroup"
            )
        ).decision
        == "ALLOW"
    )
    assert (
        policy.is_authorized(
            **_policy_request(
                sub="u-2", roles=("catalogManager",), action="manageUserGroup"
            )
        ).decision
        == "IMPLICIT_DENY"
    )
    assert (
        policy.is_authorized(
            **_policy_request(
                sub="u-2", roles=("catalogManager",), action="publishEvent"
            )
        ).decision
        == "IMPLICIT_DENY"
    )

    assert all(call["principal"]["entityType"] == "User" for call in policy.calls[:6])
    assert policy.calls[0]["principal"] == {"entityType": "User", "entityId": "u-2"}
    assert policy.calls[0]["policy_store_id"] == "store-eval"
    assert policy.calls[0]["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "manageProductSpecification",
    }
    assert policy.calls[0]["resource"] == {
        "entityType": "ProductSpecification",
        "entityId": "ps-1",
    }
    assert policy.calls[0]["context"] == {"environment": {"string": "dev"}}
    assert isinstance(policy, seams.PolicyClient)


def test_in_memory_policy_client__through_the_real_permission_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doubles = _evals()
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-eval")
    monkeypatch.setenv("GALAXY_ENVIRONMENT", "dev")
    policy = doubles.InMemoryPolicyClient()
    gate = permission.PermissionGate(policy_client=policy)
    arguments = {"id": "ps-1", "lifecycleStatus": "active"}

    allowed = gate.check(
        caller=Caller(kind="user", subject="u-2", roles=("catalogManager",)),
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert allowed.allowed is True
    assert allowed.policy_decision == "ALLOW"
    assert len(policy.calls) == 1

    denied = gate.check(
        caller=Caller(kind="user", subject="u-1"),
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert denied.allowed is False
    assert denied.refusal_reason == "permission_denied"
    assert denied.policy_decision == "IMPLICIT_DENY"

    admin = gate.check(
        caller=Caller(kind="user", subject="galaxy-admin", roles=("admin",)),
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert admin.allowed is True
    assert admin.policy_decision == "ALLOW"

    client_caller = gate.check(
        caller=Caller(kind="client", subject="client-runtime-m2m"),
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert client_caller.allowed is False
    assert client_caller.refusal_reason == "no_acting_user"
    assert len(policy.calls) == 3
    assert all(call["principal"]["entityType"] == "User" for call in policy.calls)

    monkeypatch.setenv("GALAXY_ENVIRONMENT", "prod")
    prod = gate.check(
        caller=Caller(kind="user", subject="u-2", roles=("catalogManager",)),
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert prod.allowed is False
    assert prod.refusal_reason == "permission_denied"
    assert prod.policy_decision == "EXPLICIT_DENY"

    monkeypatch.delenv("GALAXY_ENVIRONMENT")
    missing_env = gate.check(
        caller=Caller(kind="user", subject="u-2", roles=("catalogManager",)),
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert missing_env.allowed is False
    assert missing_env.refusal_reason == "permission_unavailable"
    assert len(policy.calls) == 4


def test_in_memory_policy_client__scripted_deny_and_raise_legs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doubles = _evals()
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-eval")
    monkeypatch.setenv("GALAXY_ENVIRONMENT", "dev")
    arguments = {"id": "ps-1", "lifecycleStatus": "active"}
    caller = Caller(kind="user", subject="u-2", roles=("catalogManager",))

    denying = doubles.InMemoryPolicyClient(decision="EXPLICIT_DENY")
    denied = permission.PermissionGate(policy_client=denying).check(
        caller=caller,
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert denied.allowed is False
    assert denied.refusal_reason == "permission_denied"
    assert denied.policy_decision == "EXPLICIT_DENY"
    assert len(denying.calls) == 1

    raising = doubles.InMemoryPolicyClient(raises=RuntimeError("vp unavailable"))
    unavailable = permission.PermissionGate(policy_client=raising).check(
        caller=caller,
        tool_name="updateProductSpecification",
        arguments=arguments,
    )
    assert unavailable.allowed is False
    assert unavailable.refusal_reason == "permission_unavailable"
    assert len(raising.calls) == 1


# ---------------------------------------------------------------------------
# FakeModelRegistry, FakeSecrets, FakeTokenEndpoint, MemoryAuditSink
# ---------------------------------------------------------------------------


def test_fake_model_registry__mirrors_the_delivered_binding_and_resolution_statuses() -> (
    None
):
    doubles = _evals()
    registry = doubles.FakeModelRegistry()
    base_url = "https://registry.example"
    m2m_token = "eval-m2m-token"

    resolved = profile.resolve_agent_profile(
        agent="sample-agent",
        correlation_id="corr-reg-1",
        token_provider=lambda: m2m_token,
        http=registry,
        base_url=base_url,
    )
    assert resolved.profileName == "fast"
    assert resolved.provider == "anthropic"
    assert resolved.modelId == "eval-model-haiku"
    assert resolved.fallbackProfileName is None
    assert resolved.secretReference == doubles.FAST_SECRET_ARN
    assert len(registry.requests) == 2
    assert (
        "/agentModelBinding?agent=sample-agent&limit=1" in registry.requests[0]["url"]
    )
    assert registry.requests[0]["headers"] == {
        "Authorization": f"Bearer {m2m_token}",
        "X-Correlation-Id": "corr-reg-1",
        "Accept": "application/json",
    }
    assert registry.requests[1]["url"].endswith("/modelProfileResolution/fast")

    reasoning = profile.resolve_profile(
        profile_name="reasoning",
        correlation_id="corr-reg-2",
        token_provider=lambda: m2m_token,
        http=registry,
        base_url=base_url,
    )
    assert reasoning.fallbackProfileName == "fast"

    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_agent_profile(
            agent="unbound-agent",
            correlation_id="corr-reg-3",
            token_provider=lambda: m2m_token,
            http=registry,
            base_url=base_url,
        )
    assert exc_info.value.code == "AgentNotBound"
    assert "unbound-agent" in exc_info.value.message

    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_profile(
            profile_name="off",
            correlation_id="corr-reg-4",
            token_provider=lambda: m2m_token,
            http=registry,
            base_url=base_url,
        )
    assert exc_info.value.code == "ProfileDeactivated"

    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_profile(
            profile_name="gone",
            correlation_id="corr-reg-5",
            token_provider=lambda: m2m_token,
            http=registry,
            base_url=base_url,
        )
    assert exc_info.value.code == "ProfileNotFound"

    dangling = profile.resolve_profile(
        profile_name="dangling",
        correlation_id="corr-reg-6",
        token_provider=lambda: m2m_token,
        http=registry,
        base_url=base_url,
    )
    assert dangling.secretReference == doubles.DANGLING_SECRET_ARN

    # Scripted registry failure legs.
    registry.script(profile.RegistryResponse(status=503, body="{}"))
    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_agent_profile(
            agent="sample-agent",
            correlation_id="corr-reg-7",
            token_provider=lambda: m2m_token,
            http=registry,
            base_url=base_url,
        )
    assert exc_info.value.code == "RegistryUnavailable"

    registry.script(profile.RegistryResponse(status=401, body="{}"))
    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_agent_profile(
            agent="sample-agent",
            correlation_id="corr-reg-8",
            token_provider=lambda: m2m_token,
            http=registry,
            base_url=base_url,
        )
    assert exc_info.value.code == "RegistryUnauthorized"

    registry.script(TimeoutError("registry timed out"))
    with pytest.raises(profile.ConfigurationError) as exc_info:
        profile.resolve_agent_profile(
            agent="sample-agent",
            correlation_id="corr-reg-9",
            token_provider=lambda: m2m_token,
            http=registry,
            base_url=base_url,
        )
    assert exc_info.value.code == "RegistryUnavailable"


def test_fake_model_registry__rebind_and_deactivation_apply_on_the_next_lookup() -> (
    None
):
    doubles = _evals()
    registry = doubles.FakeModelRegistry()
    base_url = "https://registry.example"

    def _resolve() -> profile.ResolvedProfile:
        return profile.resolve_agent_profile(
            agent="sample-agent",
            correlation_id="corr-rebind",
            token_provider=lambda: "eval-m2m-token",
            http=registry,
            base_url=base_url,
        )

    assert _resolve().profileName == "fast"
    registry.bind("sample-agent", "reasoning")
    rebound = _resolve()
    assert rebound.profileName == "reasoning"
    assert rebound.fallbackProfileName == "fast"
    registry.deactivate("reasoning")
    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve()
    assert exc_info.value.code == "ProfileDeactivated"
    registry.set_state("reasoning", "active")
    assert _resolve().profileName == "reasoning"
    registry.unbind("sample-agent")
    with pytest.raises(profile.ConfigurationError) as exc_info:
        _resolve()
    assert exc_info.value.code == "AgentNotBound"


def test_fake_secrets__serves_the_seed_and_maps_missing_and_unavailable_to_the_secret_errors() -> (
    None
):
    doubles = _evals()
    secrets = doubles.FakeSecrets()
    assert doubles.EVAL_SECRET_VALUE == "test-secret-value"
    assert secrets(doubles.FAST_SECRET_ARN) == "test-secret-value"
    assert secrets(doubles.EVAL_M2M_SECRET_NAME) == doubles.EVAL_M2M_CLIENT_SECRET

    cache = secrets_cache.SecretsCache(reader=secrets, clock=lambda: 1000.0)
    assert (
        cache.get_secret_value(doubles.FAST_SECRET_ARN).get_secret_value()
        == "test-secret-value"
    )
    assert secrets.calls == [
        doubles.FAST_SECRET_ARN,
        doubles.EVAL_M2M_SECRET_NAME,
        doubles.FAST_SECRET_ARN,
    ]

    with pytest.raises(secrets_cache.SecretFetchError) as exc_info:
        cache.get_secret_value(doubles.DANGLING_SECRET_ARN)
    assert exc_info.value.code == "SecretReferenceMissing"
    assert "test-secret-value" not in str(exc_info.value)

    with pytest.raises(ClientError):
        secrets(doubles.DANGLING_SECRET_ARN)

    secrets.unavailable = True
    fresh_cache = secrets_cache.SecretsCache(reader=secrets, clock=lambda: 1000.0)
    with pytest.raises(secrets_cache.SecretFetchError) as exc_info:
        fresh_cache.get_secret_value(doubles.FAST_SECRET_ARN)
    assert exc_info.value.code == "SecretStoreUnavailable"

    secrets.unavailable = False
    new_reference = (
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-other"
    )
    secrets.add(new_reference, "test-secret-value")
    assert secrets(new_reference) == "test-secret-value"
    secrets.remove(doubles.FAST_SECRET_ARN)
    with pytest.raises(ClientError):
        secrets(doubles.FAST_SECRET_ARN)


def test_fake_token_endpoint__mints_verifiable_tokens_and_serves_the_client_credentials_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doubles = _evals()
    endpoint = doubles.FakeTokenEndpoint()
    try:
        assert endpoint.web_auth_config() == AuthConfig(
            issuer=endpoint.issuer,
            audience=(endpoint.web_client_id,),
            jwks_url=endpoint.jwks_url,
        )
        assert endpoint.runtime_auth_config() == AuthConfig(
            issuer=endpoint.issuer,
            audience=(endpoint.runtime_client_id,),
            jwks_url=endpoint.jwks_url,
        )

        user = endpoint.mint_user_token(
            "u-2", ("catalogManager",), email="u-2@example.com"
        )
        caller = auth.verify_user_access_token(user, endpoint.web_auth_config())
        assert caller == Caller(
            kind="user",
            subject="u-2",
            roles=("catalogManager",),
            email="u-2@example.com",
        )

        m2m_token = endpoint.mint_client_token()
        runtime_caller = auth.verify_access_token(
            m2m_token, endpoint.runtime_auth_config()
        )
        assert runtime_caller.kind == "client"
        assert runtime_caller.subject == endpoint.runtime_client_id

        # The real m2m client-credentials path against the loopback endpoint.
        secrets = doubles.FakeSecrets()
        monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", endpoint.token_url)
        monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", endpoint.runtime_client_id)
        monkeypatch.setenv("GALAXY_M2M_SECRET_NAME", doubles.EVAL_M2M_SECRET_NAME)
        provider = m2m.M2MTokenProvider(secret_reader=secrets, monotonic=lambda: 1000.0)
        token = provider.token()
        verified = auth.verify_access_token(token, endpoint.runtime_auth_config())
        assert verified.kind == "client"
        assert verified.subject == endpoint.runtime_client_id
        assert endpoint.token_exchanges == [
            {
                "grant_type": "client_credentials",
                "client_id": endpoint.runtime_client_id,
                "granted": True,
            }
        ]
        assert doubles.EVAL_M2M_CLIENT_SECRET not in json.dumps(
            endpoint.token_exchanges
        )

        bad_provider = m2m.M2MTokenProvider(
            secret_reader=lambda _reference: "wrong-client-secret",
            monotonic=lambda: 1000.0,
        )
        with pytest.raises(m2m.M2MTokenError):
            bad_provider.token()
        assert endpoint.token_exchanges[-1]["granted"] is False
        assert "wrong-client-secret" not in json.dumps(endpoint.token_exchanges)
    finally:
        endpoint.close()


def test_memory_audit_sink__records_a_copy_and_satisfies_the_audit_writer_seam() -> (
    None
):
    doubles = _evals()
    sink = doubles.MemoryAuditSink()
    item: dict[str, Any] = {
        "correlationId": "corr-1",
        "tool": "updateProductSpecification",
        "outcome": "refused",
    }
    sink.record(item)
    item["outcome"] = "executed"
    assert sink.items == [
        {
            "correlationId": "corr-1",
            "tool": "updateProductSpecification",
            "outcome": "refused",
        }
    ]
    sink.record({"correlationId": "corr-2"})
    assert len(sink.items) == 2
    seams.set_audit_writer(sink)
    wired = seams.get_audit_writer()
    assert wired is not None
    assert wired is sink
    assert isinstance(sink, seams.AuditWriter)


def test_component_doubles_are_importable_from_the_doubles_module() -> None:
    doubles = _evals()
    components = _fake_components()
    assert doubles.FakeProductCatalog is components.FakeProductCatalog
    assert doubles.FakeNotifications is components.FakeNotifications
    assert doubles.ComponentResponse is components.ComponentResponse
    assert doubles.TransportTimeout is components.TransportTimeout
