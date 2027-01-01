"""Unit tests for ``galaxy_sample_agent.runtime.entrypoint`` (task 4.2).

Pins design › Handlers › Runtime entry and › Handlers › Tool gate, design ›
Confirmation protocol, design › Error model and design › Prompt prefix and
caching (cache usage) with the injected seams: an in-test policy client, audit
sink, gateway transport stub, model-registry HTTP stub, secrets, token provider,
clock and ULID generator, plus a scripted ADK ``BaseLlm`` standing in for the
model provider (design › Test design hooks; threat-model T-1 / T-2 / T-10 /
E-4 / E-6 / R-6 / I-6, advisory A-7).

Covered behaviours (task 4.2 verify):

* a catalog question → ``ok``, ``profile`` ``fast``, one gateway ``tools/call``,
  the correlation id propagated and the trace metadata profile ``fast``;
* an unconfirmed side-effecting call → ``confirmation_required`` with the exact
  tool and arguments, the confirmation audit row and zero gateway calls (the
  envelope wins over the model's text);
* a confirmed permitted call → one PATCH with ``X-Galaxy-Idempotency-Key`` and
  an ``executed`` audit row;
* a confirmed unpermitted call → ``refused``/``permission_denied`` with zero
  gateway calls and the refusal audit row;
* a missing or Client-kind token → 401 before any model or gateway call;
* an unexposed tool name → an ``unknown_tool`` tool error, no gateway call and
  no audit row;
* a guard ``no_acting_user`` refusal → audited refusal with no ``actingUser``;
* one same-key replay on a transport timeout and none on 409/400/deny;
* the session key is ``f"{runtimeSessionId}:{sub}"`` for the ADK session and
  the confirmation store;
* ``accept_confirmation`` runs only after the user token is verified.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import json
import time
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics.base import PowertoolsUserWarning
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from galaxy_agent_tracing.setup import TracingHandle
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import Field

from galaxy_sample_agent import auth
from galaxy_sample_agent.auth import Caller
from galaxy_sample_agent.runtime import app as runtime_app_module
from galaxy_sample_agent.runtime import (
    confirmation,
    gateway_client,
    permission,
    profile,
    secrets_cache,
)
from galaxy_sample_agent.testing import seams

ISSUER = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_test"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
WEB_CLIENT = "client-web"
M2M_CLIENT = "client-m2m"
KID = "test-key-1"
AGENT_NAME = "sample-agent"
APP_NAME = "sample-agent"
CORRELATION = "corr-123"
RUNTIME_SESSION = "runtime-session-196a9f26b28a4ad9b1c2d3e4f5a6b7c8"
M2M_TOKEN = "runtime-m2m-token-sentinel"
SECRET_VALUE = "test-secret-value"
SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-anthropic-d4e5f6"
)
ALLOWLIST = (
    "listProductSpecification",
    "getProductSpecification",
    "updateProductSpecification",
)
CLOCK_NOW = 1000.0
ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"

UPDATE_ARGS = {"id": "ps-1", "lifecycleStatus": "active"}
UPDATE_CANONICAL = b'{"id":"ps-1","lifecycleStatus":"active"}'
UPDATE_ARGS_HASH = hashlib.sha256(UPDATE_CANONICAL).hexdigest()


def _entrypoint() -> Any:
    """Import the module under test lazily so the first red run is a test fail."""
    return importlib.import_module("galaxy_sample_agent.runtime.entrypoint")


# ---------------------------------------------------------------------------
# Fake JWKS material (real RSA keys, no network)
# ---------------------------------------------------------------------------


def _b64url_int(value: int) -> str:
    byte_length = max(1, (value.bit_length() + 7) // 8)
    return (
        base64.urlsafe_b64encode(value.to_bytes(byte_length, "big"))
        .rstrip(b"=")
        .decode()
    )


def _generate_key_pair() -> tuple[str, str, dict[str, str]]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    numbers = private.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": KID,
        "n": _b64url_int(numbers.n),
        "e": _b64url_int(numbers.e),
    }
    return private_pem, public_pem, jwk


@pytest.fixture(scope="module")
def key_material() -> tuple[str, str, dict[str, str], str]:
    private_pem, public_pem, jwk = _generate_key_pair()
    other_private_pem, _other_public, _other_jwk = _generate_key_pair()
    return private_pem, public_pem, jwk, other_private_pem


class _FakeJwksClient:
    def __init__(self, keys: dict[str, str], counter: list[int]) -> None:
        self._keys = keys
        counter.append(1)

    def get_signing_key_from_jwt(self, token: str) -> Any:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if kid not in self._keys:
            raise ValueError(f"unknown kid {kid!r}")
        return SimpleNamespace(key=self._keys[kid])


@pytest.fixture(autouse=True)
def _isolate() -> Iterator[None]:
    seams.reset_seams()
    auth.reset_jwks_resolvers()
    yield
    seams.reset_seams()
    auth.reset_jwks_resolvers()


@pytest.fixture
def auth_env(
    key_material: tuple[str, str, dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    private_pem, public_pem, jwk, other_private_pem = key_material
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("GALAXY_AUTH_JWKS_URL", JWKS_URL)
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", WEB_CLIENT)
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-eval")
    monkeypatch.setenv("GALAXY_ENVIRONMENT", "dev")
    monkeypatch.setenv("GALAXY_AGENT_NAME", AGENT_NAME)
    monkeypatch.setenv("GALAXY_MODEL_REGISTRY_API_URL", "https://registry.example")
    counter: list[int] = []
    factory = lambda _url: _FakeJwksClient({jwk["kid"]: public_pem}, counter)
    auth.get_resolver(JWKS_URL, client_factory=factory, clock=lambda: 1000.0)
    return SimpleNamespace(
        private_pem=private_pem,
        other_private_pem=other_private_pem,
        counter=counter,
        web_client=WEB_CLIENT,
        m2m_client=M2M_CLIENT,
    )


def _user_token(
    auth_env: Any,
    *,
    sub: str = "u-2",
    groups: Sequence[str] = ("catalogManager",),
    **overrides: Any,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub,
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
        "client_id": WEB_CLIENT,
        "aud": WEB_CLIENT,
        "cognito:groups": list(groups),
        "email": f"{sub}@example.com",
    }
    claims.update(overrides)
    return jwt.encode(
        claims, auth_env.private_pem, algorithm="RS256", headers={"kid": KID}
    )


def _client_token(auth_env: Any) -> str:
    now = int(time.time())
    claims = {
        # sub == client_id is the delivered Client-kind rule; aud keeps the
        # audience check passing so the ClientPrincipal branch is exercised.
        "sub": M2M_CLIENT,
        "client_id": M2M_CLIENT,
        "aud": WEB_CLIENT,
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
    }
    return jwt.encode(
        claims, auth_env.private_pem, algorithm="RS256", headers={"kid": KID}
    )


# ---------------------------------------------------------------------------
# Doubles: model registry, gateway, policy, audit, LLM, tracing
# ---------------------------------------------------------------------------


def _profile_resolved(name: str, **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "profileName": name,
        "provider": "anthropic",
        "baseUrl": "https://93.184.216.34",
        "modelId": "claude-3-5-haiku-20241022",
        "authType": "apiKey",
        "secretReference": SECRET_ARN,
        "timeoutSeconds": 30,
        "maxTokens": 2048,
        "fallbackProfileName": None,
        "state": "active",
    }
    values.update(overrides)
    return values


@dataclass
class ModelRegistryStub:
    bindings: dict[str, str]
    profiles: dict[str, dict[str, Any]]
    requests: list[dict[str, Any]] = field(default_factory=list)

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> profile.RegistryResponse:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "timeout_s": timeout_s,
            }
        )
        if "/agentModelBinding" in url:
            agent = AGENT_NAME
            binding = self.bindings.get(agent)
            if binding is None:
                return profile.RegistryResponse(status=200, body="[]")
            return profile.RegistryResponse(
                status=200,
                body=json.dumps([{"agent": agent, "profileName": binding}]),
            )
        marker = "/modelProfileResolution/"
        if marker in url:
            name = url.rsplit(marker, 1)[1]
            record = self.profiles.get(name)
            if record is None:
                return profile.RegistryResponse(
                    status=404, body=json.dumps({"reason": "ProfileNotFound"})
                )
            status_override = record.get("status")
            if isinstance(status_override, int):
                return profile.RegistryResponse(status=status_override, body="{}")
            state = record.get("state", "active")
            if state == "inactive":
                return profile.RegistryResponse(
                    status=409, body=json.dumps({"reason": "ProfileDeactivated"})
                )
            if state == "dangling":
                return profile.RegistryResponse(
                    status=409, body=json.dumps({"reason": "SecretReferenceMissing"})
                )
            payload = {key: value for key, value in record.items() if key != "state"}
            return profile.RegistryResponse(status=200, body=json.dumps(payload))
        raise AssertionError(f"unexpected model-registry URL {url!r}")


def _tools_payload() -> list[dict[str, Any]]:
    return [
        {
            "name": "listProductSpecification",
            "description": "List product specifications.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "lifecycleStatus": {"type": "string", "enum": ["draft", "active"]},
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
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "additionalProperties": False,
            },
        },
    ]


GUARD_NO_ACTING_USER = {"category": "no_acting_user"}


class GatewayStub:
    """In-process gateway transport double (initialize / tools/list / tools/call)."""

    def __init__(
        self,
        *,
        outcomes: dict[str, list[Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        session_id: str = "mcp-session-0001",
        tools_list_response: Any = None,
    ) -> None:
        self.tools = tools if tools is not None else _tools_payload()
        self.outcomes: dict[str, list[Any]] = {
            key: list(value) for key, value in (outcomes or {}).items()
        }
        self.session_id = session_id
        self.tools_list_response = tools_list_response
        self.requests: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    def _next_outcome(self, tool: str) -> Any:
        queue = self.outcomes.get(tool)
        if queue:
            return queue.pop(0)
        return json.dumps({"tool": tool, "ok": True})

    def __call__(
        self,
        http_method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> gateway_client.GatewayHttpResponse:
        payload: Any = json.loads(body.decode("utf-8")) if body else None
        method = payload.get("method") if isinstance(payload, dict) else None
        self.requests.append(
            {
                "http_method": http_method,
                "url": url,
                "headers": dict(headers),
                "payload": payload,
                "method": method,
                "timeout_s": timeout_s,
            }
        )
        if method == "initialize":
            return gateway_client.GatewayHttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {"tools": {"listChanged": True}},
                            "serverInfo": {
                                "name": "agentcore-gateway",
                                "version": "1.0.0",
                            },
                        },
                    }
                ),
                headers={
                    "content-type": "application/json",
                    "Mcp-Session-Id": self.session_id,
                },
            )
        if method == "notifications/initialized":
            return gateway_client.GatewayHttpResponse(status=202, body="", headers={})
        if method == "tools/list":
            if self.tools_list_response is not None:
                if isinstance(self.tools_list_response, BaseException):
                    raise self.tools_list_response
                return self.tools_list_response
            return gateway_client.GatewayHttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"tools": self.tools},
                    }
                ),
                headers={"content-type": "application/json"},
            )
        if method == "tools/call":
            params = payload["params"]
            name = params["name"]
            arguments = params["arguments"]
            self.calls.append(
                {"name": name, "arguments": dict(arguments), "headers": dict(headers)}
            )
            outcome = self._next_outcome(name)
            if isinstance(outcome, BaseException):
                raise outcome
            if isinstance(outcome, dict):
                error = {
                    "code": -32000,
                    "message": "component error",
                    "data": {
                        "component": outcome.get("component", "product-catalog"),
                        "category": outcome["category"],
                    },
                }
                if outcome.get("reason") is not None:
                    error["data"]["reason"] = outcome["reason"]
                return gateway_client.GatewayHttpResponse(
                    status=200,
                    body=json.dumps(
                        {"jsonrpc": "2.0", "id": payload["id"], "error": error}
                    ),
                    headers={"content-type": "application/json"},
                )
            return gateway_client.GatewayHttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"content": [{"type": "text", "text": str(outcome)}]},
                    }
                ),
                headers={"content-type": "application/json"},
            )
        raise AssertionError(f"unexpected JSON-RPC method {method!r}")


class InMemoryPolicyClient:
    """Delivered Cedar matrix: catalogManager/admin allow in dev, default deny."""

    def __init__(
        self,
        *,
        decision: str | None = None,
        raises: BaseException | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.decision = decision
        self.raises = raises

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]] | None,
    ) -> permission.IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": dict(principal),
                "action": dict(action),
                "resource": dict(resource),
                "context": dict(context),
                "entities": [dict(entity) for entity in (entities or [])],
            }
        )
        if self.raises is not None:
            raise self.raises
        if self.decision is not None:
            return permission.IsAuthorizedResult(decision=self.decision)
        roles: set[str] = set()
        if entities:
            role_set = entities[0].get("attributes", {}).get("roles", {}).get("set", [])
            roles = {item["string"] for item in role_set if "string" in item}
        environment = context.get("environment", {})
        environment_value = (
            environment.get("string") if isinstance(environment, Mapping) else None
        )
        permitted = principal.get("entityType") == "User" and (
            "admin" in roles or "catalogManager" in roles
        )
        if permitted and environment_value == "dev":
            return permission.IsAuthorizedResult(decision="ALLOW")
        return permission.IsAuthorizedResult(decision="IMPLICIT_DENY")


class MemoryAuditSink:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def record(self, item: Mapping[str, Any]) -> None:
        self.items.append(dict(item))


class RaisingAuditSink:
    """Audit sink double whose every append fails (threat-model R-1)."""

    def __init__(self) -> None:
        self.attempts: int = 0

    def record(self, item: Mapping[str, Any]) -> None:
        self.attempts += 1
        raise RuntimeError("audit table unavailable")


class RecordingMetrics:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.dimensions: dict[str, Any] = {}
        self.flushes = 0
        self.clears = 0

    def add_dimension(self, name: str, value: Any) -> None:
        self.dimensions[name] = value

    def add_metric(self, name: str, unit: str, value: Any) -> None:
        self.calls.append(
            {
                "name": name,
                "unit": unit,
                "value": value,
                "dimensions": dict(self.dimensions),
            }
        )

    def flush_metrics(self) -> None:
        self.flushes += 1

    def clear_metrics(self) -> None:
        self.dimensions.clear()
        self.clears += 1


def _emf_documents(text: str) -> list[dict[str, Any]]:
    """Parse the EMF metric documents from captured stdout."""
    documents: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(payload, dict) and "_aws" in payload:
            documents.append(payload)
    return documents


@pytest.fixture(autouse=True)
def _isolate_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test its own metrics recorder (no shared singleton state)."""
    from galaxy_sample_agent.runtime import audit as audit_module
    from galaxy_sample_agent.runtime import model as model_module

    entrypoint = _entrypoint()
    monkeypatch.setattr(entrypoint, "_metrics", RecordingMetrics())
    monkeypatch.setattr(model_module, "_metrics", RecordingMetrics())
    monkeypatch.setattr(audit_module, "_metrics", RecordingMetrics())


class ScriptedLlm(BaseLlm):
    """In-test ADK ``BaseLlm`` emitting a scripted turn sequence."""

    model: str = "scripted"
    script: list[Any] = Field(default_factory=list)
    requests: list[LlmRequest] = Field(default_factory=list)
    usage: Any = None

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        self.requests.append(llm_request)
        index = len(self.requests) - 1
        if index < len(self.script):
            entry = self.script[index]
            if isinstance(entry, BaseException):
                raise entry
            if isinstance(entry, types.Content):
                yield LlmResponse(content=entry, usage_metadata=self.usage)
            else:
                yield LlmResponse(
                    content=types.Content(
                        role="model", parts=[types.Part(text=str(entry))]
                    ),
                    usage_metadata=self.usage,
                )
        else:
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="done")]),
                usage_metadata=self.usage,
            )


class ScriptedModelFactory:
    """Per-request model factory: pops one script per model built."""

    def __init__(self, scripts: Sequence[Sequence[Any]], usage: Any = None) -> None:
        self._scripts = [list(script) for script in scripts]
        self._usage = usage
        self.calls: list[tuple[str, str]] = []
        self.models: list[ScriptedLlm] = []

    def __call__(self, resolved: profile.ResolvedProfile, credential: str) -> BaseLlm:
        self.calls.append((resolved.profileName, credential))
        script = self._scripts.pop(0) if self._scripts else ["done"]
        model = ScriptedLlm(model="scripted", script=script, usage=self._usage)
        self.models.append(model)
        return model


class FakeLangfuseClient:
    def __init__(self) -> None:
        self.trace_id_seeds: list[str | None] = []
        self.observations: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.flush_count = 0

    def create_trace_id(self, *, seed: str | None = None) -> str:
        self.trace_id_seeds.append(seed)
        return f"trace-{seed}"

    @contextmanager
    def start_as_current_observation(self, **kwargs: Any) -> Any:
        self.observations.append(kwargs)
        yield SimpleNamespace()

    def update_current_span(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def flush(self) -> None:
        self.flush_count += 1


def _function_call_content(name: str, arguments: dict[str, Any]) -> types.Content:
    return types.Content(
        role="model",
        parts=[types.Part(function_call=types.FunctionCall(name=name, args=arguments))],
    )


@dataclass
class Harness:
    runtime: Any
    gateway: GatewayStub
    registry: ModelRegistryStub
    audit: Any
    policy: InMemoryPolicyClient
    factory: ScriptedModelFactory
    langfuse: FakeLangfuseClient
    propagate: list[dict[str, Any]]
    secrets_calls: list[str]
    session_service: InMemorySessionService


def _build_harness(
    auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scripts: Sequence[Sequence[Any]],
    registry: ModelRegistryStub | None = None,
    gateway: GatewayStub | None = None,
    policy: InMemoryPolicyClient | None = None,
    secrets_reader: Any = None,
    tracing_enabled: bool = True,
    allowlist: Sequence[str] = ALLOWLIST,
    session_service: InMemorySessionService | None = None,
    usage: Any = None,
    audit_writer: Any = None,
    token_provider: Any = None,
) -> Harness:
    entrypoint = _entrypoint()
    registry_stub = (
        registry
        if registry is not None
        else ModelRegistryStub(
            bindings={AGENT_NAME: "fast"}, profiles={"fast": _profile_resolved("fast")}
        )
    )
    gateway_stub = gateway if gateway is not None else GatewayStub()
    audit_sink = audit_writer if audit_writer is not None else MemoryAuditSink()
    policy_client = policy if policy is not None else InMemoryPolicyClient()
    factory = ScriptedModelFactory(scripts, usage=usage)
    langfuse = FakeLangfuseClient()
    propagate: list[dict[str, Any]] = []

    @contextmanager
    def fake_propagate(**kwargs: Any) -> Any:
        propagate.append(kwargs)
        yield

    monkeypatch.setattr("galaxy_agent_tracing.adk.propagate_attributes", fake_propagate)
    secrets_calls: list[str] = []

    def reader(reference: str) -> str:
        secrets_calls.append(reference)
        if secrets_reader is not None:
            return secrets_reader(reference)
        return SECRET_VALUE

    seams.set_secrets(reader)
    seams.set_token_provider(
        token_provider if token_provider is not None else (lambda: M2M_TOKEN)
    )
    seams.set_http(registry_stub)
    seams.set_gateway_transport(gateway_stub)
    seams.set_policy_client(policy_client)
    seams.set_audit_writer(audit_sink)
    seams.set_clock(lambda: CLOCK_NOW)
    seams.set_ulid(lambda: ULID)

    handle = (
        TracingHandle(enabled=True, client=langfuse)
        if tracing_enabled
        else TracingHandle(enabled=False)
    )
    dependencies = entrypoint.RuntimeDependencies(
        token_provider=seams.get_token_provider(),
        http=seams.get_http(),
        secrets=seams.get_secrets(),
        gateway_transport=seams.get_gateway_transport(),
        policy_client=seams.get_policy_client(),
        audit_writer=seams.get_audit_writer(),
        clock=seams.get_clock(),
        ulid=seams.get_ulid(),
        model_factory=factory,
        tracing_handle=handle,
    )
    service = (
        session_service if session_service is not None else InMemorySessionService()
    )
    runtime = entrypoint.Runtime(
        dependencies=dependencies,
        agent_name=AGENT_NAME,
        allowlist=allowlist,
        gateway_url="https://gateway.example/mcp",
        session_service=service,
    )
    return Harness(
        runtime=runtime,
        gateway=gateway_stub,
        registry=registry_stub,
        audit=audit_sink,
        policy=policy_client,
        factory=factory,
        langfuse=langfuse,
        propagate=propagate,
        secrets_calls=secrets_calls,
        session_service=service,
    )


def _invocation(
    token: str | None,
    *,
    message: str = "which product specifications are active?",
    session_id: str | None = "sess-3f7a9c2e1b4d4e8a9c2f5d6e7f8a9b0c",
    runtime_session: str | None = RUNTIME_SESSION,
    correlation: str = CORRELATION,
    confirm: Mapping[str, Any] | None = None,
    extra_payload: Mapping[str, Any] | None = None,
) -> runtime_app_module.InvocationRequest:
    payload: dict[str, Any] = {"message": message}
    if session_id is not None:
        payload["sessionId"] = session_id
    if confirm is not None:
        payload["confirm"] = dict(confirm)
    if extra_payload is not None:
        payload.update(extra_payload)
    headers: dict[str, str] = {"x-correlation-id": correlation}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return runtime_app_module.InvocationRequest(
        payload=payload,
        headers=headers,
        correlation_id=correlation,
        session_id=runtime_session,
    )


def _session_key(sub: str) -> str:
    return f"{RUNTIME_SESSION}:{sub}"


def _accept_pending(
    harness: Harness,
    *,
    tool: str,
    arguments: Mapping[str, Any],
    sub: str,
) -> confirmation.AcceptedConfirmation:
    store = harness.runtime.confirmation_store
    pending = store.propose(
        session_id=_session_key(sub),
        sub=sub,
        tool=tool,
        arguments=arguments,
        correlation_id=CORRELATION,
    )
    accepted = confirmation.accept_confirmation(
        confirmation.ConfirmationRequest(
            sessionId=_session_key(sub),
            sub=sub,
            correlationId=CORRELATION,
            confirm=confirmation.ConfirmChoice(id=pending.id, approve=True),
        ),
        store,
    )
    assert accepted is not None
    return accepted


def _gate(
    harness: Harness,
    *,
    caller_token: str,
    sub: str = "u-2",
    roles: Sequence[str] = ("catalogManager",),
    exposed_tools: frozenset[str] | None = None,
) -> Any:
    return harness.runtime.tool_gate(
        caller=Caller(kind="user", subject=sub, roles=tuple(roles)),
        correlation_id=CORRELATION,
        caller_token=caller_token,
        session_id=_session_key(sub),
        allowlist=ALLOWLIST,
        exposed_tools=exposed_tools
        if exposed_tools is not None
        else frozenset(ALLOWLIST),
    )


# ---------------------------------------------------------------------------
# Catalog question end to end (ok, profile fast, one tools/call, trace)
# ---------------------------------------------------------------------------


def test_entrypoint__catalog_question_ok_profile_fast_one_tools_call_and_trace_metadata(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content(
                    "listProductSpecification", {"lifecycleStatus": "active"}
                ),
                "The active product specifications are: ps-2.",
            ]
        ],
        gateway=GatewayStub(
            outcomes={
                "listProductSpecification": [
                    '{"items":[{"id":"ps-2","lifecycleStatus":"active"}]}'
                ]
            }
        ),
    )
    token = _user_token(auth_env, sub="u-1", groups=())
    body = harness.runtime.handle(_invocation(token))

    assert body["status"] == "ok"
    assert body["agent"] == "sample-agent"
    assert body["profile"] == "fast"
    assert body["sessionId"] == "sess-3f7a9c2e1b4d4e8a9c2f5d6e7f8a9b0c"
    assert body["correlationId"] == CORRELATION
    assert "ps-2" in body["answer"]
    assert body["confirmation"] is None
    assert body["refusal"] is None
    assert SECRET_VALUE not in json.dumps(body)

    assert len(harness.gateway.calls) == 1
    call = harness.gateway.calls[0]
    assert call["name"] == "listProductSpecification"
    assert call["arguments"] == {"lifecycleStatus": "active"}
    assert call["headers"]["X-Correlation-Id"] == CORRELATION
    assert call["headers"]["X-Galaxy-Caller-Token"] == token
    assert call["headers"]["Authorization"] == f"Bearer {M2M_TOKEN}"
    assert "X-Galaxy-Idempotency-Key" not in call["headers"]

    assert harness.propagate[0]["metadata"]["model_profile"] == "fast"
    assert harness.propagate[0]["user_id"] == "u-1"
    assert harness.langfuse.trace_id_seeds == [CORRELATION]
    assert harness.factory.calls == [("fast", SECRET_VALUE)]
    assert harness.secrets_calls == [SECRET_ARN]
    assert harness.audit.items == []
    assert harness.policy.calls == []


def test_entrypoint__cache_usage_is_normalised_into_trace_metadata(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entrypoint = _entrypoint()
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=2000,
        candidates_token_count=100,
        total_token_count=2100,
        cached_content_token_count=1200,
    )
    metrics = RecordingMetrics()
    monkeypatch.setattr(entrypoint, "_metrics", metrics)
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[[_function_call_content("listProductSpecification", {}), "done"]],
        usage=usage,
    )

    harness.runtime.handle(_invocation(_user_token(auth_env, sub="u-1", groups=())))

    usage_updates = [u for u in harness.langfuse.updates if "metadata" in u]
    assert len(usage_updates) == 1
    assert usage_updates[0]["metadata"] == {
        "cache_read_input_tokens": "1200",
        "cache_ratio": "0.60",
    }
    metric_names = [call["name"] for call in metrics.calls]
    assert "ModelInputTokens" in metric_names
    assert "ModelCacheReadTokens" in metric_names
    assert metrics.flushes == 1
    assert metrics.clears == 1


def test_entrypoint__model_usage_metrics_are_emitted_as_emf_without_dimension_leak(
    auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recwarn: pytest.WarningsRecorder,
) -> None:
    entrypoint = _entrypoint()
    provider = Metrics(namespace="Galaxy", service="sample-agent")
    monkeypatch.setattr(entrypoint, "_metrics", provider)
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=2000,
        candidates_token_count=100,
        total_token_count=2100,
        cached_content_token_count=1200,
    )
    registry = ModelRegistryStub(
        bindings={AGENT_NAME: "fast"},
        profiles={
            "fast": _profile_resolved("fast"),
            "reasoning": _profile_resolved("reasoning"),
        },
    )
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("listProductSpecification", {}),
                "first answer",
            ],
            [
                _function_call_content("listProductSpecification", {}),
                "second answer",
            ],
        ],
        registry=registry,
        usage=usage,
    )
    token = _user_token(auth_env, sub="u-1", groups=())

    first = harness.runtime.handle(
        _invocation(token, message="first", session_id="sess-1")
    )
    assert first["profile"] == "fast"

    documents = _emf_documents(capsys.readouterr().out)
    assert len(documents) == 1
    first_document = documents[0]
    definition = first_document["_aws"]["CloudWatchMetrics"][0]
    assert definition["Namespace"] == "Galaxy"
    assert sorted(metric["Name"] for metric in definition["Metrics"]) == [
        "ModelCacheReadTokens",
        "ModelInputTokens",
    ]
    assert first_document["Agent"] == "sample-agent"
    assert first_document["ModelProfile"] == "fast"
    assert first_document["ModelInputTokens"] == [2000.0]
    assert first_document["ModelCacheReadTokens"] == [1200.0]
    assert provider.provider.metric_set == {}
    assert provider.provider.dimension_set == {}
    assert provider.provider.dimension_sets == []

    registry.bindings[AGENT_NAME] = "reasoning"
    second = harness.runtime.handle(
        _invocation(token, message="second", session_id="sess-1")
    )
    assert second["profile"] == "reasoning"

    later = _emf_documents(capsys.readouterr().out)
    assert len(later) == 1
    assert later[0]["ModelProfile"] == "reasoning"
    assert later[0]["ModelProfile"] != "fast"
    assert not any(
        isinstance(warning.message, PowertoolsUserWarning) for warning in recwarn.list
    )


# ---------------------------------------------------------------------------
# Confirmation gate: unconfirmed → confirmation_required (zero gateway calls)
# ---------------------------------------------------------------------------


def test_entrypoint__unconfirmed_side_effecting_call_returns_confirmation_required_with_zero_gateway_calls(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "The update was executed successfully.",
            ]
        ],
        registry=ModelRegistryStub(
            bindings={AGENT_NAME: "fast"}, profiles={"fast": _profile_resolved("fast")}
        ),
    )
    token = _user_token(auth_env, sub="u-2", groups=("catalogManager",))
    body = harness.runtime.handle(
        _invocation(token, message="set ps-1 to active", session_id="sess-1")
    )

    # The deterministic confirmation_required envelope wins over the model text.
    assert body["status"] == "confirmation_required"
    assert body["refusal"] is None
    assert body["answer"] == "The update was executed successfully."
    block = body["confirmation"]
    assert block["tool"] == "updateProductSpecification"
    assert block["arguments"] == UPDATE_ARGS
    assert block["id"]
    assert block["expiresAt"] == "1970-01-01T00:26:40Z"
    assert block["id"]

    assert harness.gateway.calls == []
    assert harness.policy.calls == []

    rows = harness.audit.items
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "refused"
    assert row["reason"] == "confirmation_missing"
    assert row["actingUser"] == "u-2"
    assert row["agent"] == "sample-agent"
    assert row["tool"] == "updateProductSpecification"
    assert row["component"] == "product-catalog"
    assert row["confirmationId"] == block["id"]
    assert row["argsHash"] == UPDATE_ARGS_HASH
    assert row["correlationId"] == CORRELATION
    assert "idempotencyKey" not in row
    assert "confirmedAt" not in row

    pending = harness.runtime.confirmation_store.pending_for(_session_key("u-2"), "u-2")
    assert pending is not None
    assert pending.id == block["id"]
    assert pending.tool == "updateProductSpecification"


def test_entrypoint__confirmed_permitted_call_executes_with_idempotency_key_and_executed_audit_row(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "Confirmation required.",
            ],
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "The update was executed.",
            ],
        ],
        gateway=GatewayStub(
            outcomes={
                "updateProductSpecification": [
                    '{"id":"ps-1","lifecycleStatus":"active"}'
                ]
            }
        ),
    )
    token = _user_token(auth_env, sub="u-2", groups=("catalogManager",))
    first = harness.runtime.handle(
        _invocation(token, message="set ps-1 to active", session_id="sess-1")
    )
    assert first["status"] == "confirmation_required"
    pending_id = first["confirmation"]["id"]

    second = harness.runtime.handle(
        _invocation(
            token,
            message="confirm",
            session_id="sess-1",
            confirm={"id": pending_id, "approve": True},
        )
    )

    assert second["status"] == "ok"
    assert second["profile"] == "fast"
    assert second["answer"] == "The update was executed."
    assert second["confirmation"] is None
    assert second["refusal"] is None

    assert len(harness.gateway.calls) == 1
    call = harness.gateway.calls[0]
    assert call["name"] == "updateProductSpecification"
    assert call["arguments"] == UPDATE_ARGS
    expected_key = (
        "idem-"
        + hashlib.sha256(
            f"u-2|updateProductSpecification|{UPDATE_ARGS_HASH}|{pending_id}".encode()
        ).hexdigest()[:32]
    )
    assert call["headers"]["X-Galaxy-Idempotency-Key"] == expected_key
    assert call["headers"]["X-Galaxy-Caller-Token"] == token
    assert call["headers"]["X-Correlation-Id"] == CORRELATION
    assert call["headers"]["Authorization"] == f"Bearer {M2M_TOKEN}"

    assert len(harness.policy.calls) == 1
    policy_call = harness.policy.calls[0]
    assert policy_call["principal"] == {"entityType": "User", "entityId": "u-2"}
    assert policy_call["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "manageProductSpecification",
    }
    assert policy_call["resource"] == {
        "entityType": "ProductSpecification",
        "entityId": "ps-1",
    }
    assert policy_call["context"]["environment"] == {"string": "dev"}
    assert policy_call["policy_store_id"] == "store-eval"
    roles = policy_call["entities"][0]["attributes"]["roles"]["set"]
    assert {"string": "catalogManager"} in roles

    executed = [row for row in harness.audit.items if row["outcome"] == "executed"]
    assert len(executed) == 1
    row = executed[0]
    assert row["actingUser"] == "u-2"
    assert row["agent"] == "sample-agent"
    assert row["tool"] == "updateProductSpecification"
    assert row["component"] == "product-catalog"
    assert row["confirmationId"] == pending_id
    assert row["idempotencyKey"] == expected_key
    assert row["argsHash"] == UPDATE_ARGS_HASH
    assert row["confirmedAt"] == "1970-01-01T00:16:40.000Z"
    assert row["correlationId"] == CORRELATION
    assert row["expiresAt"] == int(CLOCK_NOW) + 7_776_000
    assert SECRET_VALUE not in json.dumps(row)

    # Request 1 wrote one refused/confirmation_missing row.
    refused = [r for r in harness.audit.items if r["outcome"] == "refused"]
    assert len(refused) == 1
    assert refused[0]["reason"] == "confirmation_missing"


def test_entrypoint__confirmed_unpermitted_call_is_refused_permission_denied_with_zero_gateway_calls(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "Confirmation required.",
            ],
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "The update was refused.",
            ],
        ],
    )
    token = _user_token(auth_env, sub="u-1", groups=())
    first = harness.runtime.handle(
        _invocation(token, message="set ps-1 to active", session_id="sess-1")
    )
    pending_id = first["confirmation"]["id"]

    second = harness.runtime.handle(
        _invocation(
            token,
            message="confirm",
            session_id="sess-1",
            confirm={"id": pending_id, "approve": True},
        )
    )

    assert second["status"] == "refused"
    assert second["refusal"] == {
        "tool": "updateProductSpecification",
        "reason": "permission_denied",
    }
    assert second["confirmation"] is None
    assert harness.gateway.calls == []

    assert len(harness.policy.calls) == 1
    assert harness.policy.calls[0]["principal"] == {
        "entityType": "User",
        "entityId": "u-1",
    }

    refused = [
        row for row in harness.audit.items if row["reason"] == "permission_denied"
    ]
    assert len(refused) == 1
    row = refused[0]
    assert row["outcome"] == "refused"
    assert row["actingUser"] == "u-1"
    assert row["tool"] == "updateProductSpecification"
    assert row["component"] == "product-catalog"
    assert row["correlationId"] == CORRELATION
    assert row["argsHash"] == UPDATE_ARGS_HASH
    assert "confirmationId" not in row
    assert "idempotencyKey" not in row


def test_entrypoint__permission_unavailable_fails_closed_with_zero_gateway_calls(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = InMemoryPolicyClient(raises=RuntimeError("vp unavailable"))
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "Confirmation required.",
            ],
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "The update was refused.",
            ],
        ],
        policy=policy,
    )
    token = _user_token(auth_env, sub="u-2", groups=("catalogManager",))
    first = harness.runtime.handle(
        _invocation(token, message="set ps-1 to active", session_id="sess-1")
    )
    second = harness.runtime.handle(
        _invocation(
            token,
            message="confirm",
            session_id="sess-1",
            confirm={"id": first["confirmation"]["id"], "approve": True},
        )
    )

    assert second["status"] == "refused"
    assert second["refusal"] == {
        "tool": "updateProductSpecification",
        "reason": "permission_unavailable",
    }
    assert harness.gateway.calls == []
    rows = [
        row for row in harness.audit.items if row["reason"] == "permission_unavailable"
    ]
    assert len(rows) == 1
    assert rows[0]["actingUser"] == "u-2"


# ---------------------------------------------------------------------------
# Caller validation: 401 before any model or gateway call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token_kind", ["missing", "bad_signature", "client_kind", "expired"]
)
def test_entrypoint__missing_or_client_token_is_rejected_with_401_before_any_model_or_gateway_call(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch, token_kind: str
) -> None:
    harness = _build_harness(auth_env, monkeypatch, scripts=[["should not run"]])
    now = int(time.time())
    if token_kind == "missing":
        token: str | None = None
    elif token_kind == "bad_signature":
        claims = {
            "sub": "u-2",
            "token_use": "access",
            "iss": ISSUER,
            "exp": now + 3600,
            "iat": now,
            "aud": WEB_CLIENT,
            "client_id": WEB_CLIENT,
        }
        token = jwt.encode(
            claims, auth_env.other_private_pem, algorithm="RS256", headers={"kid": KID}
        )
    elif token_kind == "client_kind":
        token = _client_token(auth_env)
    else:
        token = _user_token(
            auth_env, sub="u-2", groups=("catalogManager",), exp=now - 10
        )

    with pytest.raises(runtime_app_module.UnauthorizedError):
        harness.runtime.handle(_invocation(token))

    assert harness.registry.requests == []
    assert harness.gateway.requests == []
    assert harness.factory.calls == []
    assert harness.secrets_calls == []
    assert harness.policy.calls == []
    assert harness.audit.items == []


def test_entrypoint__http_wrapper_maps_missing_token_to_401_without_detail(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(auth_env, monkeypatch, scripts=[["should not run"]])
    client = TestClient(runtime_app_module.create_app(harness.runtime.handle))
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={"X-Correlation-Id": "corr-401"},
    )
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "Unauthorized"}}
    assert response.headers["X-Correlation-Id"] == "corr-401"
    assert harness.gateway.requests == []


# ---------------------------------------------------------------------------
# Envelope parsing and HTTP error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "hi", "sessionId": "sess-1", "unexpected": True},
        {"message": "", "sessionId": "sess-1"},
        {"message": "hi"},  # no sessionId and no AgentCore session header
        {"message": "x" * 8001, "sessionId": "sess-1"},
    ],
    ids=["unknown_field", "blank_message", "missing_session", "too_long_message"],
)
def test_entrypoint__malformed_envelope_is_a_400_before_any_model_or_gateway_call(
    auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    harness = _build_harness(auth_env, monkeypatch, scripts=[["should not run"]])
    token = _user_token(auth_env, sub="u-2")
    invocation = runtime_app_module.InvocationRequest(
        payload=payload,
        headers={"authorization": f"Bearer {token}", "x-correlation-id": CORRELATION},
        correlation_id=CORRELATION,
        session_id=None,
    )
    with pytest.raises(runtime_app_module.InvalidRequestError):
        harness.runtime.handle(invocation)
    assert harness.registry.requests == []
    assert harness.gateway.requests == []
    assert harness.factory.calls == []


def test_entrypoint__http_wrapper_maps_a_malformed_envelope_to_400_without_echoing_values(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(auth_env, monkeypatch, scripts=[["should not run"]])
    client = TestClient(runtime_app_module.create_app(harness.runtime.handle))
    token = _user_token(auth_env, sub="u-2")
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1", "secret_marker": "do-not-echo"},
        headers={
            "Authorization": f"Bearer {token}",
            "X-Correlation-Id": "corr-400",
        },
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "InvalidRequest"
    assert "do-not-echo" not in json.dumps(response.json())
    assert response.headers["X-Correlation-Id"] == "corr-400"


# ---------------------------------------------------------------------------
# Configuration errors (binding/profile/secret)
# ---------------------------------------------------------------------------


def test_entrypoint__unbound_agent_returns_configuration_error_without_a_model_or_gateway_call(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        registry=ModelRegistryStub(
            bindings={}, profiles={"fast": _profile_resolved("fast")}
        ),
    )
    body = harness.runtime.handle(_invocation(_user_token(auth_env, sub="u-2")))
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "AgentNotBound"
    assert "sample-agent" in body["error"]["message"]
    assert harness.factory.calls == []
    assert harness.gateway.requests == []
    assert harness.audit.items == []


def test_entrypoint__deactivated_bound_profile_returns_configuration_error_naming_the_profile(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        registry=ModelRegistryStub(
            bindings={AGENT_NAME: "fast"},
            profiles={"fast": _profile_resolved("fast", state="inactive")},
        ),
    )
    body = harness.runtime.handle(_invocation(_user_token(auth_env, sub="u-2")))
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "ProfileDeactivated"
    assert "fast" in body["error"]["message"]
    assert harness.factory.calls == []
    assert harness.gateway.requests == []


def test_entrypoint__secret_failure_returns_configuration_error_naming_only_the_reference(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_reader(reference: str) -> str:
        raise secrets_cache.SecretFetchError("SecretReferenceMissing", reference)

    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        secrets_reader=failing_reader,
    )
    body = harness.runtime.handle(_invocation(_user_token(auth_env, sub="u-2")))
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "SecretReferenceMissing"
    assert SECRET_ARN in body["error"]["message"]
    assert SECRET_VALUE not in json.dumps(body)
    assert harness.factory.calls == []
    assert harness.gateway.requests == []


def test_entrypoint__http_wrapper_maps_configuration_error_to_500(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        registry=ModelRegistryStub(bindings={}, profiles={}),
    )
    client = TestClient(runtime_app_module.create_app(harness.runtime.handle))
    response = client.post(
        "/invocations",
        json={"message": "hi", "sessionId": "sess-1"},
        headers={
            "Authorization": f"Bearer {_user_token(auth_env, sub='u-2')}",
            "X-Correlation-Id": "corr-500",
        },
    )
    assert response.status_code == 500
    assert response.json()["status"] == "configuration_error"
    assert response.json()["error"]["code"] == "AgentNotBound"
    assert response.headers["X-Correlation-Id"] == "corr-500"


# ---------------------------------------------------------------------------
# Tool gate: allowlist/exposure, guard refusal, replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "exposed"),
    [
        ("deleteProductSpecification", frozenset(ALLOWLIST)),
        ("listProductSpecification", frozenset({"getProductSpecification"})),
    ],
    ids=["not_allowlisted", "allowlisted_but_not_exposed"],
)
def test_entrypoint__unexposed_tool_is_an_unknown_tool_error_with_no_gateway_call_and_no_audit_row(
    auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    exposed: frozenset[str],
) -> None:
    harness = _build_harness(auth_env, monkeypatch, scripts=[["should not run"]])
    gate = _gate(
        harness,
        caller_token=_user_token(auth_env, sub="u-2"),
        exposed_tools=exposed,
    )
    with pytest.raises(gateway_client.ToolError) as exc_info:
        asyncio.run(gate(tool, {"id": "ps-1"}))
    assert exc_info.value.category == "unknown_tool"
    assert exc_info.value.message.endswith(": unknown_tool")
    assert harness.gateway.calls == []
    assert harness.audit.items == []


def test_entrypoint__guard_no_acting_user_refusal_is_audited_as_a_refusal(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("listProductSpecification", {}),
                "The catalog could not be read.",
            ]
        ],
        gateway=GatewayStub(
            outcomes={"listProductSpecification": [{"category": "no_acting_user"}]}
        ),
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )

    assert body["status"] == "refused"
    assert body["refusal"] == {
        "tool": "listProductSpecification",
        "reason": "no_acting_user",
    }
    assert len(harness.audit.items) == 1
    row = harness.audit.items[0]
    assert row["outcome"] == "refused"
    assert row["reason"] == "no_acting_user"
    assert row["tool"] == "listProductSpecification"
    assert row["component"] == "product-catalog"
    assert row["correlationId"] == CORRELATION
    assert "actingUser" not in row
    assert "confirmationId" not in row


def test_entrypoint__one_same_key_replay_on_a_transport_timeout(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = GatewayStub(
        outcomes={
            "updateProductSpecification": [
                gateway_client.GatewayTimeoutError("timeout"),
                '{"id":"ps-1","lifecycleStatus":"active"}',
            ]
        }
    )
    harness = _build_harness(
        auth_env, monkeypatch, scripts=[["should not run"]], gateway=gateway
    )
    accepted = _accept_pending(
        harness,
        tool="updateProductSpecification",
        arguments=UPDATE_ARGS,
        sub="u-2",
    )
    gate = _gate(harness, caller_token=_user_token(auth_env, sub="u-2"))
    result = asyncio.run(gate("updateProductSpecification", UPDATE_ARGS))

    assert result == '{"id":"ps-1","lifecycleStatus":"active"}'
    assert len(gateway.calls) == 2
    expected_key = (
        "idem-"
        + hashlib.sha256(
            f"u-2|updateProductSpecification|{UPDATE_ARGS_HASH}|{accepted.id}".encode()
        ).hexdigest()[:32]
    )
    for call in gateway.calls:
        assert call["headers"]["X-Galaxy-Idempotency-Key"] == expected_key
        assert "X-Galaxy-Caller-Token" in call["headers"]
    executed = [row for row in harness.audit.items if row["outcome"] == "executed"]
    assert len(executed) == 1
    assert executed[0]["idempotencyKey"] == expected_key
    assert executed[0]["confirmationId"] == accepted.id


@pytest.mark.parametrize("category", ["state_conflict", "validation_error"])
def test_entrypoint__no_replay_on_a_component_409_or_400(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch, category: str
) -> None:
    gateway = GatewayStub(
        outcomes={
            "updateProductSpecification": [
                {
                    "component": "product-catalog",
                    "category": category,
                    "reason": "denied",
                }
            ]
        }
    )
    harness = _build_harness(
        auth_env, monkeypatch, scripts=[["should not run"]], gateway=gateway
    )
    _accept_pending(
        harness, tool="updateProductSpecification", arguments=UPDATE_ARGS, sub="u-2"
    )
    gate = _gate(harness, caller_token=_user_token(auth_env, sub="u-2"))

    with pytest.raises(gateway_client.ToolError) as exc_info:
        asyncio.run(gate("updateProductSpecification", UPDATE_ARGS))

    assert exc_info.value.category == category
    assert len(gateway.calls) == 1
    rows = [row for row in harness.audit.items if row["outcome"] == "refused"]
    assert len(rows) == 1
    assert rows[0]["reason"] == "component_error"
    assert rows[0]["actingUser"] == "u-2"
    assert gate.refusal is not None
    assert gate.refusal.reason == "component_error"


def test_entrypoint__permission_deny_makes_no_gateway_call_and_no_replay(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        policy=InMemoryPolicyClient(decision="EXPLICIT_DENY"),
    )
    _accept_pending(
        harness, tool="updateProductSpecification", arguments=UPDATE_ARGS, sub="u-2"
    )
    gate = _gate(harness, caller_token=_user_token(auth_env, sub="u-2"))

    result = asyncio.run(gate("updateProductSpecification", UPDATE_ARGS))

    assert "permission_denied" in result
    assert harness.gateway.calls == []
    assert len(harness.policy.calls) == 1
    rows = [row for row in harness.audit.items if row["reason"] == "permission_denied"]
    assert len(rows) == 1
    assert rows[0]["actingUser"] == "u-2"


# ---------------------------------------------------------------------------
# Session key and confirmation ownership
# ---------------------------------------------------------------------------


def test_entrypoint__session_key_is_runtime_session_id_colon_sub_for_adk_and_confirmation_store(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = InMemorySessionService()
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "Confirmation required.",
            ]
        ],
        session_service=service,
    )
    token = _user_token(auth_env, sub="u-2", groups=("catalogManager",))
    body = harness.runtime.handle(
        _invocation(token, message="set ps-1 to active", session_id="sess-1")
    )
    assert body["status"] == "confirmation_required"
    assert body["sessionId"] == "sess-1"

    sessions = service.sessions[APP_NAME]["u-2"]
    assert list(sessions.keys()) == [_session_key("u-2")]

    pending = harness.runtime.confirmation_store.pending_for(_session_key("u-2"), "u-2")
    assert pending is not None
    assert pending.sessionId == _session_key("u-2")
    assert pending.sub == "u-2"


def test_entrypoint__confirm_from_another_user_is_a_400_confirmation_mismatch_with_no_state_change(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "Confirmation required.",
            ]
        ],
    )
    token_u2 = _user_token(auth_env, sub="u-2", groups=("catalogManager",))
    first = harness.runtime.handle(
        _invocation(token_u2, message="set ps-1 to active", session_id="sess-1")
    )
    pending_id = first["confirmation"]["id"]

    token_u1 = _user_token(auth_env, sub="u-1", groups=())
    with pytest.raises(runtime_app_module.InvalidRequestError) as exc_info:
        harness.runtime.handle(
            _invocation(
                token_u1,
                message="confirm",
                session_id="sess-1",
                confirm={"id": pending_id, "approve": True},
            )
        )
    assert exc_info.value.code == "ConfirmationMismatch"
    assert (
        harness.runtime.confirmation_store.pending_for(_session_key("u-2"), "u-2")
        is not None
    )
    assert (
        harness.runtime.confirmation_store.accepted_for(
            _session_key("u-1"),
            "u-1",
            tool="updateProductSpecification",
            args_hash=UPDATE_ARGS_HASH,
        )
        is None
    )


def test_entrypoint__accept_confirmation_runs_only_after_the_user_token_is_verified(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("updateProductSpecification", UPDATE_ARGS),
                "Confirmation required.",
            ]
        ],
    )
    token = _user_token(auth_env, sub="u-2", groups=("catalogManager",))
    first = harness.runtime.handle(
        _invocation(token, message="set ps-1 to active", session_id="sess-1")
    )
    pending_id = first["confirmation"]["id"]

    with pytest.raises(runtime_app_module.UnauthorizedError):
        harness.runtime.handle(
            _invocation(
                None,
                message="confirm",
                session_id="sess-1",
                confirm={"id": pending_id, "approve": True},
            )
        )

    store = harness.runtime.confirmation_store
    assert store.pending_for(_session_key("u-2"), "u-2") is not None
    assert (
        store.accepted_for(
            _session_key("u-2"),
            "u-2",
            tool="updateProductSpecification",
            args_hash=UPDATE_ARGS_HASH,
        )
        is None
    )


def test_entrypoint__module_accept_confirmation_uses_the_runtime_store(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entrypoint = _entrypoint()
    harness = _build_harness(auth_env, monkeypatch, scripts=[["done"]])
    store = harness.runtime.confirmation_store
    pending = store.propose(
        session_id=_session_key("u-2"),
        sub="u-2",
        tool="updateProductSpecification",
        arguments=UPDATE_ARGS,
        correlation_id=CORRELATION,
    )
    accepted = entrypoint.accept_confirmation(
        confirmation.ConfirmationRequest(
            sessionId=_session_key("u-2"),
            sub="u-2",
            correlationId=CORRELATION,
            confirm=confirmation.ConfirmChoice(id=pending.id, approve=True),
        ),
        store=store,
    )
    assert accepted is not None
    assert accepted.id == pending.id
    assert accepted.argsHash == UPDATE_ARGS_HASH


# ---------------------------------------------------------------------------
# Provider fallback (one hop)
# ---------------------------------------------------------------------------


def test_entrypoint__provider_fallback_retries_once_on_the_fallback_profile(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ModelRegistryStub(
        bindings={AGENT_NAME: "reasoning"},
        profiles={
            "reasoning": _profile_resolved("reasoning", fallbackProfileName="fast"),
            "fast": _profile_resolved("fast"),
        },
    )
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[[TimeoutError("provider timed out")], ["fallback answer"]],
        registry=registry,
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )

    assert body["status"] == "ok"
    assert body["profile"] == "fast"
    assert body["answer"] == "fallback answer"
    assert [name for name, _ in harness.factory.calls] == ["reasoning", "fast"]
    assert len(harness.factory.models) == 2
    assert harness.factory.models[0].requests  # the primary model was invoked
    assert harness.factory.models[1].requests  # the fallback model was invoked once
    assert harness.langfuse.trace_id_seeds == [CORRELATION, CORRELATION]


def test_entrypoint__no_fallback_on_a_non_provider_error(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ModelRegistryStub(
        bindings={AGENT_NAME: "reasoning"},
        profiles={
            "reasoning": _profile_resolved("reasoning", fallbackProfileName="fast"),
            "fast": _profile_resolved("fast"),
        },
    )
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[[RuntimeError("bad request")]],
        registry=registry,
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )

    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "ModelProviderConfigError"
    assert [name for name, _ in harness.factory.calls] == ["reasoning"]


def test_entrypoint__unresolvable_fallback_profile_reports_both_profiles(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ModelRegistryStub(
        bindings={AGENT_NAME: "reasoning"},
        profiles={
            "reasoning": _profile_resolved("reasoning", fallbackProfileName="missing")
        },
    )
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[[TimeoutError("provider timed out")]],
        registry=registry,
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )

    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "FallbackProfileUnresolvable"
    assert "reasoning" in body["error"]["message"]
    assert "missing" in body["error"]["message"]
    assert [name for name, _ in harness.factory.calls] == ["reasoning"]
    assert harness.factory.models[0].requests
    assert harness.factory.models[0].requests and len(harness.factory.models) == 1


# ---------------------------------------------------------------------------
# Error paths: guard refusal on a side-effecting tool, audit write failure,
# tracing off, identity of the running app module, process defaults
# ---------------------------------------------------------------------------


def test_entrypoint__guard_no_acting_user_refusal_on_a_side_effecting_call_is_audited_without_acting_user(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = GatewayStub(
        outcomes={"updateProductSpecification": [{"category": "no_acting_user"}]}
    )
    harness = _build_harness(
        auth_env, monkeypatch, scripts=[["should not run"]], gateway=gateway
    )
    _accept_pending(
        harness, tool="updateProductSpecification", arguments=UPDATE_ARGS, sub="u-2"
    )
    gate = _gate(harness, caller_token=_user_token(auth_env, sub="u-2"))

    with pytest.raises(gateway_client.ToolError) as exc_info:
        asyncio.run(gate("updateProductSpecification", UPDATE_ARGS))

    assert exc_info.value.category == "no_acting_user"
    assert len(gateway.calls) == 1
    assert gate.refusal is not None
    assert gate.refusal.reason == "no_acting_user"
    rows = harness.audit.items
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "refused"
    assert row["reason"] == "no_acting_user"
    assert row["tool"] == "updateProductSpecification"
    assert row["component"] == "product-catalog"
    assert "actingUser" not in row
    assert "confirmationId" not in row
    assert row["argsHash"] == UPDATE_ARGS_HASH


def test_entrypoint__audit_write_failure_keeps_a_refusal_refused_with_a_contained_error(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RaisingAuditSink()
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        audit_writer=sink,
    )
    gate = _gate(harness, caller_token=_user_token(auth_env, sub="u-2"))
    result = asyncio.run(gate("updateProductSpecification", UPDATE_ARGS))

    assert sink.attempts == 1
    assert "audit_write_failed" in result
    assert "permission_denied" not in result
    assert gate.confirmation is not None
    assert gate.refusal is None
    assert harness.gateway.calls == []


def test_entrypoint__audit_write_failure_on_permission_denied_still_refuses_with_a_contained_error(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RaisingAuditSink()
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        policy=InMemoryPolicyClient(decision="EXPLICIT_DENY"),
        audit_writer=sink,
    )
    _accept_pending(
        harness, tool="updateProductSpecification", arguments=UPDATE_ARGS, sub="u-2"
    )
    gate = _gate(harness, caller_token=_user_token(auth_env, sub="u-2"))
    result = asyncio.run(gate("updateProductSpecification", UPDATE_ARGS))

    assert sink.attempts == 1
    assert "audit_write_failed" in result
    assert gate.refusal is not None
    assert gate.refusal.reason == "permission_denied"
    assert harness.gateway.calls == []


def test_entrypoint__tracing_disabled_still_completes_the_turn_and_emits_no_span(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=2000, cached_content_token_count=1200
    )
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["plain answer"]],
        tracing_enabled=False,
        usage=usage,
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )
    assert body["status"] == "ok"
    assert body["answer"] == "plain answer"
    assert harness.propagate == []


def test_entrypoint__errors_are_raised_as_the_running_main_app_module_classes(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import types as py_types

    harness = _build_harness(auth_env, monkeypatch, scripts=[["should not run"]])
    fake_main = py_types.ModuleType("__main__")

    class MainInvalidRequestError(Exception):
        def __init__(self, message: str | None = None, *, code: str = "InvalidRequest"):
            self.code = code
            self.message = message

    class MainUnauthorizedError(Exception):
        pass

    fake_main.InvalidRequestError = MainInvalidRequestError  # type: ignore[attr-defined]
    fake_main.UnauthorizedError = MainUnauthorizedError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "__main__", fake_main)

    with pytest.raises(MainInvalidRequestError):
        harness.runtime.handle(_invocation(None, extra_payload={"unexpected": True}))
    with pytest.raises(MainUnauthorizedError):
        harness.runtime.handle(_invocation(None))


def test_entrypoint__secret_store_generic_failure_is_a_configuration_error_naming_the_reference(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_reader(reference: str) -> str:
        raise RuntimeError("kms unavailable")

    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        secrets_reader=broken_reader,
    )
    body = harness.runtime.handle(_invocation(_user_token(auth_env, sub="u-2")))
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "SecretStoreUnavailable"
    assert SECRET_ARN in body["error"]["message"]
    assert harness.factory.calls == []


def test_entrypoint__provider_failure_without_a_fallback_declared_reports_unavailable(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[[TimeoutError("provider timed out")]],
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "ModelProviderUnavailable"
    assert "fast" in body["error"]["message"]
    assert [name for name, _ in harness.factory.calls] == ["fast"]


@pytest.mark.parametrize(
    ("fallback_error", "expected_code"),
    [
        (TimeoutError("fallback timed out"), "ModelProviderUnavailable"),
        (RuntimeError("fallback rejected"), "ModelProviderConfigError"),
    ],
    ids=["fallback_provider_failure", "fallback_non_provider_error"],
)
def test_entrypoint__failed_fallback_reports_both_profiles(
    auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    fallback_error: BaseException,
    expected_code: str,
) -> None:
    registry = ModelRegistryStub(
        bindings={AGENT_NAME: "reasoning"},
        profiles={
            "reasoning": _profile_resolved("reasoning", fallbackProfileName="fast"),
            "fast": _profile_resolved("fast"),
        },
    )
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[[TimeoutError("provider timed out")], [fallback_error]],
        registry=registry,
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == expected_code
    assert "reasoning" in body["error"]["message"]
    assert "fast" in body["error"]["message"]
    assert [name for name, _ in harness.factory.calls] == ["reasoning", "fast"]


def test_entrypoint__fallback_profile_with_dangling_secret_is_unresolvable(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fallback_secret = (
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-other-000000"
    )
    registry = ModelRegistryStub(
        bindings={AGENT_NAME: "reasoning"},
        profiles={
            "reasoning": _profile_resolved("reasoning", fallbackProfileName="fast"),
            "fast": _profile_resolved("fast", secretReference=fallback_secret),
        },
    )

    def reader(reference: str) -> str:
        if reference == fallback_secret:
            raise secrets_cache.SecretFetchError("SecretReferenceMissing", reference)
        return SECRET_VALUE

    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[[TimeoutError("provider timed out")]],
        registry=registry,
        secrets_reader=reader,
    )
    body = harness.runtime.handle(
        _invocation(_user_token(auth_env, sub="u-1", groups=()))
    )
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "FallbackProfileUnresolvable"
    assert "fast" in body["error"]["message"]
    assert "SecretReferenceMissing" in body["error"]["message"]
    assert [name for name, _ in harness.factory.calls] == ["reasoning"]


def test_entrypoint__handle_request_uses_one_process_default_runtime_and_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entrypoint = _entrypoint()
    entrypoint.reset_default_runtime()
    created: list[Any] = []
    handled: list[Any] = []

    class FakeRuntime:
        def __init__(self) -> None:
            created.append(self)

        def handle(self, invocation: Any) -> dict[str, Any]:
            handled.append(invocation)
            return {"status": "ok"}

    monkeypatch.setattr(entrypoint, "Runtime", FakeRuntime)
    invocation = SimpleNamespace()
    try:
        assert entrypoint.handle_request(invocation) == {"status": "ok"}
        assert entrypoint.handle_request(invocation) == {"status": "ok"}
        assert len(created) == 1
        assert len(handled) == 2
        entrypoint.reset_default_runtime()
        entrypoint.handle_request(invocation)
        assert len(created) == 2
    finally:
        entrypoint.reset_default_runtime()


def test_entrypoint__tracing_is_set_up_once_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entrypoint = _entrypoint()
    entrypoint.reset_default_runtime()
    setup_calls: list[int] = []
    handle = TracingHandle(enabled=False)

    def fake_setup() -> TracingHandle:
        setup_calls.append(1)
        return handle

    monkeypatch.setattr(entrypoint, "setup_tracing", fake_setup)
    try:
        first = entrypoint.Runtime(agent_name=AGENT_NAME)
        second = entrypoint.Runtime(agent_name=AGENT_NAME)
        assert len(setup_calls) == 1
        assert first._tracing_handle is handle
        assert second._tracing_handle is handle
    finally:
        entrypoint.reset_default_runtime()


# ---------------------------------------------------------------------------
# F2: gateway discovery and auth-configuration failures are contained
# ---------------------------------------------------------------------------


def _post_through_app(
    harness: Harness,
    token: str | None,
    *,
    correlation: str = CORRELATION,
    session_id: str = "sess-1",
    message: str = "which product specifications are active?",
) -> Any:
    client = TestClient(runtime_app_module.create_app(harness.runtime.handle))
    headers: dict[str, str] = {"X-Correlation-Id": correlation}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/invocations",
        json={"message": message, "sessionId": session_id},
        headers=headers,
    )


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (
            gateway_client.GatewayHttpResponse(status=503, body=""),
            "GatewayUnavailable",
        ),
        (
            gateway_client.GatewayHttpResponse(status=401, body=""),
            "GatewayUnauthorized",
        ),
        (
            gateway_client.GatewayHttpResponse(
                status=200,
                body="not-json",
                headers={"content-type": "application/json"},
            ),
            "GatewayUnavailable",
        ),
        (gateway_client.GatewayTimeoutError("timeout"), "GatewayUnavailable"),
    ],
    ids=[
        "gateway_503",
        "gateway_401",
        "malformed_tools_list",
        "gateway_transport_timeout",
    ],
)
def test_entrypoint__gateway_tools_list_failure_is_a_contained_configuration_error(
    auth_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    failure: Any,
    expected_code: str,
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        gateway=GatewayStub(tools_list_response=failure),
    )
    token = _user_token(auth_env, sub="u-1", groups=())
    response = _post_through_app(harness, token, correlation="corr-gateway-discovery")

    assert response.status_code == 500
    assert response.headers["X-Correlation-Id"] == "corr-gateway-discovery"
    body = response.json()
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == expected_code
    assert "sample-agent" in body["error"]["message"]
    assert SECRET_VALUE not in response.text
    assert "gateway.example" not in response.text
    assert "not-json" not in response.text
    assert harness.gateway.calls == []
    assert not any(model.requests for model in harness.factory.models)
    assert harness.audit.items == []


def test_entrypoint__schema_rejecting_tools_list_is_a_contained_configuration_error(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = [
        {
            "name": "listProductSpecification",
            "description": "List product specifications.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"oneOf": [{"type": "string"}, {"type": "integer"}]}
                },
            },
        }
    ]
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        gateway=GatewayStub(tools=tools),
    )
    token = _user_token(auth_env, sub="u-1", groups=())
    response = _post_through_app(harness, token, correlation="corr-schema-reject")

    assert response.status_code == 500
    assert response.headers["X-Correlation-Id"] == "corr-schema-reject"
    body = response.json()
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "GatewayUnavailable"
    assert "sample-agent" in body["error"]["message"]
    assert "oneOf" not in response.text
    assert harness.gateway.calls == []
    assert not any(model.requests for model in harness.factory.models)
    assert harness.audit.items == []


def test_entrypoint__m2m_token_failure_at_gateway_discovery_is_gateway_unauthorized(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued: list[int] = []

    def token_provider() -> str:
        issued.append(1)
        if len(issued) == 1:
            return M2M_TOKEN
        raise RuntimeError("client credentials grant failed")

    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[["should not run"]],
        token_provider=token_provider,
    )
    token = _user_token(auth_env, sub="u-1", groups=())
    response = _post_through_app(harness, token, correlation="corr-m2m-failure")

    assert response.status_code == 500
    assert response.headers["X-Correlation-Id"] == "corr-m2m-failure"
    body = response.json()
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "GatewayUnauthorized"
    assert "sample-agent" in body["error"]["message"]
    assert len(issued) == 2
    assert harness.registry.requests
    assert harness.gateway.requests == []
    assert harness.gateway.calls == []
    assert not any(model.requests for model in harness.factory.models)


@pytest.mark.parametrize(
    "missing_variable",
    ["GALAXY_AUTH_ISSUER", "GALAXY_AUTH_JWKS_URL", "GALAXY_AUTH_AUDIENCE"],
)
def test_entrypoint__missing_auth_configuration_is_a_contained_configuration_error(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch, missing_variable: str
) -> None:
    monkeypatch.delenv(missing_variable, raising=False)
    harness = _build_harness(auth_env, monkeypatch, scripts=[["should not run"]])
    token = _user_token(auth_env, sub="u-1", groups=())
    response = _post_through_app(harness, token, correlation="corr-auth-config")

    assert response.status_code == 500
    assert response.headers["X-Correlation-Id"] == "corr-auth-config"
    body = response.json()
    assert body["status"] == "configuration_error"
    assert body["error"]["code"] == "AuthConfigurationInvalid"
    assert "sample-agent" in body["error"]["message"]
    assert missing_variable not in response.text
    assert harness.registry.requests == []
    assert harness.gateway.requests == []
    assert harness.factory.calls == []
    assert harness.secrets_calls == []
    assert harness.policy.calls == []
    assert harness.audit.items == []


def test_entrypoint__auth_configuration_is_resolved_once_and_not_reread_per_request(
    auth_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _build_harness(
        auth_env,
        monkeypatch,
        scripts=[
            [
                _function_call_content("listProductSpecification", {}),
                "The catalog answer.",
            ]
        ],
    )
    for variable in (
        "GALAXY_AUTH_ISSUER",
        "GALAXY_AUTH_JWKS_URL",
        "GALAXY_AUTH_AUDIENCE",
    ):
        monkeypatch.delenv(variable, raising=False)
    token = _user_token(auth_env, sub="u-1", groups=())
    response = _post_through_app(harness, token, correlation="corr-auth-cached")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.headers["X-Correlation-Id"] == "corr-auth-cached"
