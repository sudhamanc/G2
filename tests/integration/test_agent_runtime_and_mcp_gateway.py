"""Integration tests for `add-agent-runtime-and-mcp-gateway` (task 7.2).

No container and no AWS: the sample agent runs in-process through the real
``entrypoint.Runtime`` (auth, per-request binding lookup + profile resolution,
Secrets Manager cache, ADK turn, tool gate, confirmation store, Verified
Permissions gate through the injected Cedar-matrix policy client, audit
sink), the real ``GatewayMcpClient`` and the real ``gateway_guard.interceptor``
inside ``LocalGateway``, with the component doubles. The model-registry
read-only boundary runs against the **real** model-registry router and
handlers through the delivered ``tests/contract/model_registry_wsgi.py``
harness.

Scenarios covered (see ``factory/test-report.md`` for the full matrix):

* sample agent through the gateway on ``fast`` — ok, profile fast, catalog read,
  correlation id propagated and echoed, trace names ``sample-agent`` and
  records profile ``fast``; catalog failure reported honestly without invented
  data;
* per-request profile resolution error matrix — unbound, deactivated, dangling
  secret reference, out-of-band removed profile, unreachable secret store;
  no model call, no substitute profile;
* rebind / deactivation / re-activation apply on the next request of the same
  runtime instance (no restart);
* model provider credential fetched at run time and never exposed
  (``test-secret-value`` absent from logs, trace metadata, tool payloads and
  the answer; the reference named only);
* provider fallback — ``reasoning -> fast`` one-hop on timeout with log +
  metric; unresolvable fallback reports both reasons with no fallback call;
  missing fallback stops the chain; fallback call failure reports both
  attempts; 401 produces ``ModelProviderConfigError`` with no fallback;
* side-effecting confirmed update applies once under retry (same idempotency
  key, original result, one state transition, one event); distinct confirmed
  actions are keyed separately;
* the runtime M2M identity is read-only on the model registry (real handlers):
  binding lookup and resolution succeed for the Client caller with no
  credential value; every profile/binding write is 403, writes a denied
  ``identity_audit_entry`` row with actor and correlation id and leaves the
  registry unchanged; admin user update succeeds, non-admin refused;
* model-registry resolution scenarios (full configuration, repeatable and
  side-effect free, distinguishable failures, service identity with echoed
  correlation id, unreachable secret store fails resolution without a model
  call).

A ``@pytest.mark.cloud`` variant repeats the read-only boundary against
deployed dev plus the deployed gateway ``tools/list`` and one catalog read
through the gateway; it is skipped unless ``GALAXY_RUN_CLOUD_TESTS=1``.
"""

from __future__ import annotations

import contextlib
import copy
import itertools
import json
import logging
import os
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics.base import PowertoolsUserWarning
from botocore.exceptions import ClientError
from galaxy_agent_tracing.setup import TracingHandle
from google.adk.sessions import InMemorySessionService

ROOT = Path(__file__).resolve().parents[2]

# The delivered model-registry harness is imported read-only. It installs the
# model-registry fakes and the caller injection at import; the tests re-apply
# the caller injection around every call and reset the harness per test.
sys.path.insert(0, str(ROOT / "tests" / "contract"))
import model_registry_wsgi  # noqa: E402

from galaxy_common.auth import Caller  # noqa: E402
from galaxy_common.policy import IsAuthorizedResult  # noqa: E402

from model_registry import deps as model_registry_deps  # noqa: E402
from galaxy_sample_agent import auth  # noqa: E402
from galaxy_sample_agent.evals import doubles, fake_components  # noqa: E402
from galaxy_sample_agent.evals.fake_components import tmf_error  # noqa: E402
from galaxy_sample_agent.gateway_guard.config import GuardConfig  # noqa: E402
from galaxy_sample_agent.runtime import (  # noqa: E402
    app as runtime_app,
    entrypoint,
    gateway_client,
    m2m,
    metrics as runtime_metrics_module,
    model as model_module,
    secrets_cache,
)
from galaxy_sample_agent.runtime import profile as profile_module  # noqa: E402
from galaxy_sample_agent.testing import seams  # noqa: E402

AGENT_NAME = "sample-agent"
SAMPLE_AGENT_ALLOWLIST = (
    "listProductSpecification",
    "getProductSpecification",
    "updateProductSpecification",
)
FAST_SECRET_ARN = doubles.FAST_SECRET_ARN
DANGLING_SECRET_ARN = doubles.DANGLING_SECRET_ARN
SECRET_VALUE = doubles.EVAL_SECRET_VALUE  # "test-secret-value"
M2M_SECRET_NAME = doubles.EVAL_M2M_SECRET_NAME
UPDATE_ARGS: dict[str, Any] = {"id": "ps-1", "lifecycleStatus": "active"}
RUNTIME_CLIENT_ID = "client-agent-runtime"
CLOCK_NOW = 1000.0
EM_DASH = "\u2014"

CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _deterministic_ulid(instant: float, sequence: int) -> str:
    value = (int(instant * 1000) << 80) | sequence
    chars = [""] * 26
    for index in range(25, -1, -1):
        chars[index] = CROCKFORD32[value & 31]
        value >>= 5
    return "".join(chars)


def _tool_call(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {"tool_call": {"name": name, "arguments": dict(arguments)}}


def _final_text(text: str) -> dict[str, Any]:
    return {"final_text": text}


def _tool_error_responses(model: doubles.ScriptedLlm) -> list[Mapping[str, Any]]:
    """Every ``{"error": {...}}`` function response the scripted model saw."""
    responses: list[Mapping[str, Any]] = []
    for request in model.requests:
        for content in request.contents:
            for part in content.parts or []:
                function_response = part.function_response
                if function_response is None:
                    continue
                body = function_response.response
                if isinstance(body, Mapping) and "error" in body:
                    responses.append(body)
    return responses


def _tool_result_dump(model: doubles.ScriptedLlm) -> str:
    """Text of every function response the model saw (tool outputs as data)."""
    payloads = [
        part.function_response.response
        for request in model.requests
        for content in request.contents
        for part in (content.parts or [])
        if part.function_response is not None
    ]
    return json.dumps(payloads, default=str)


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


@dataclass
class ScriptedFactory:
    """Per-request model factory returning a ``ScriptedLlm`` for the turn."""

    script_for: Callable[[profile_module.ResolvedProfile], Sequence[Any]] | None = None
    script: list[Any] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    models: list[doubles.ScriptedLlm] = field(default_factory=list)

    def set(self, script: Sequence[Any]) -> None:
        self.script = list(script)

    def __call__(
        self, resolved: profile_module.ResolvedProfile, credential: str
    ) -> Any:
        self.calls.append((resolved.profileName, credential))
        entries = (
            list(self.script_for(resolved))
            if self.script_for is not None
            else list(self.script)
        )
        scripted = doubles.ScriptedLlm(script=entries)
        self.models.append(scripted)
        return scripted


class FakeLangfuseClient:
    """Captures the trace scope calls and span metadata updates."""

    def __init__(self) -> None:
        self.observations: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    def create_trace_id(self, *, seed: str | None = None) -> str:
        return f"trace-{seed}"

    @contextmanager
    def start_as_current_observation(self, **kwargs: Any) -> Iterator[None]:
        self.observations.append(kwargs)
        yield

    def update_current_span(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def flush(self) -> None:
        return None


class RecordingMetrics:
    """Records one EMF metric set per event and the flush/clear of each set.

    Mirrors the production Powertools contract used by the runtime's metric
    helper (add_dimension -> add_metric -> flush_metrics -> clear_metrics) so
    the emitted dimensions are captured at each ``add_metric`` call.
    """

    def __init__(self) -> None:
        self.dimensions: list[tuple[str, Any]] = []
        self._dimensions: dict[str, Any] = {}
        self.metrics: list[tuple[str, str, Any]] = []
        self.emissions: list[tuple[str, str, Any, dict[str, Any]]] = []
        self.flushes = 0
        self.clears = 0

    def add_dimension(self, name: str, value: Any) -> None:
        self.dimensions.append((name, value))
        self._dimensions[name] = value

    def add_metric(self, name: str, unit: str, value: Any) -> None:
        self.metrics.append((name, unit, value))
        self.emissions.append((name, unit, value, dict(self._dimensions)))

    def flush_metrics(self) -> None:
        self.flushes += 1

    def clear_metrics(self) -> None:
        self._dimensions.clear()
        self.clears += 1

    def clear_default_dimensions(self) -> None:
        self._dimensions.clear()


class RaisingAuditSink:
    """An audit sink whose append always fails (refusal stays refused)."""

    def __init__(self) -> None:
        self.attempts: list[dict[str, Any]] = []

    def record(self, item: Mapping[str, Any]) -> None:
        self.attempts.append(dict(item))
        raise RuntimeError("dynamodb unavailable")


class LogCapture(logging.Handler):
    """Captures records emitted through a Powertools logger handler."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextlib.contextmanager
def _capture_loggers(*loggers: logging.Logger) -> Iterator[LogCapture]:
    capture = LogCapture()
    for logger in loggers:
        logger.addHandler(capture)
    try:
        yield capture
    finally:
        for logger in loggers:
            logger.removeHandler(capture)


@contextmanager
def _patched_environment(updates: Mapping[str, str]) -> Iterator[None]:
    previous: dict[str, str | None] = {key: os.environ.get(key) for key in updates}
    os.environ.update(updates)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _environment(token_endpoint: doubles.FakeTokenEndpoint) -> dict[str, str]:
    return {
        "GALAXY_AUTH_ISSUER": token_endpoint.issuer,
        "GALAXY_AUTH_JWKS_URL": token_endpoint.jwks_url,
        "GALAXY_AUTH_AUDIENCE": token_endpoint.web_client_id,
        "GALAXY_VP_POLICY_STORE_ID": "store-eval",
        "GALAXY_ENVIRONMENT": "dev",
        "GALAXY_AGENT_NAME": AGENT_NAME,
        "GALAXY_MODEL_REGISTRY_API_URL": "https://registry.eval.invalid",
        "GALAXY_AGENT_TOOL_ALLOWLIST": ",".join(SAMPLE_AGENT_ALLOWLIST),
        "GALAXY_M2M_CLIENT_ID": token_endpoint.runtime_client_id,
        "GALAXY_AUTH_TOKEN_ENDPOINT": token_endpoint.token_url,
        "GALAXY_M2M_SECRET_NAME": M2M_SECRET_NAME,
    }


@dataclass
class RuntimeStack:
    token_endpoint: doubles.FakeTokenEndpoint
    gateway: doubles.LocalGateway
    catalog: fake_components.FakeProductCatalog
    notifications: fake_components.FakeNotifications
    registry: doubles.FakeModelRegistry
    secrets: doubles.FakeSecrets
    policy: Any
    audit: Any
    runtime: entrypoint.Runtime
    factory: ScriptedFactory
    propagate: list[dict[str, Any]]
    langfuse: FakeLangfuseClient
    minted_m2m: list[str]
    clock_state: list[float]
    secrets_calls: list[str]

    def token(self, sub: str, roles: Sequence[str] = ()) -> str:
        return self.token_endpoint.mint_user_token(sub, roles=roles)

    def set_script(self, script: Sequence[Any]) -> None:
        self.factory.set(script)

    def invoke(
        self,
        token: str,
        *,
        message: str = "Which product specifications are active?",
        session_id: str = "sess-int-1",
        correlation: str = "corr-int-1",
        confirm: Mapping[str, Any] | None = None,
        runtime_session: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"message": message, "sessionId": session_id}
        if confirm is not None:
            payload["confirm"] = dict(confirm)
        invocation = runtime_app.InvocationRequest(
            payload=payload,
            headers={
                "authorization": f"Bearer {token}",
                "x-correlation-id": correlation,
            },
            correlation_id=correlation,
            session_id=runtime_session if runtime_session is not None else session_id,
        )
        return dict(self.runtime.handle(invocation))

    def gateway_tool_calls(self, tool: str | None = None) -> list[Any]:
        return [
            record
            for record in self.gateway.requests
            if record.method == "tools/call"
            and (tool is None or record.tool == tool)
        ]

    def accepted_for(
        self, session_key: str, sub: str, *, tool: str, args_hash: str
    ) -> Any:
        return self.runtime.confirmation_store.accepted_for(
            session_key, sub, tool=tool, args_hash=args_hash
        )


@contextmanager
def runtime_stack(
    *,
    bindings: Mapping[str, str] | None = None,
    profiles: Mapping[str, doubles.FakeProfile] | None = None,
    policy: Any | None = None,
    audit_writer: Any | None = None,
    allowlist: Sequence[str] | None = None,
    script_for: Callable[[profile_module.ResolvedProfile], Sequence[Any]] | None = None,
    tracing_enabled: bool = True,
    catalog_specifications: Mapping[str, Mapping[str, Any]] | None = None,
    notifications_seed: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    secrets_unavailable: bool = False,
    guard_audience: Sequence[str] | None = None,
    timeout_delay_s: float = 0.05,
) -> Iterator[RuntimeStack]:
    """One in-process runtime stack: doubles + the real runtime entry point.

    Mirrors the deterministic evaluation stack, with the production
    ``SecretsCache`` (reader = the in-memory secret store double) so a dangling
    reference and an unreachable store map through the real secret cache. Every
    seam and process cache is reset before and after.
    """
    seams.reset_seams()
    auth.reset_jwks_resolvers()
    m2m.reset_token_cache()
    secrets_cache.reset_cache()

    token_endpoint = doubles.FakeTokenEndpoint()
    registry = doubles.FakeModelRegistry(
        profiles=profiles,
        bindings=bindings if bindings is not None else None,
    )
    fake_secrets = doubles.FakeSecrets()
    if secrets_unavailable:
        fake_secrets.unavailable = True
    secrets_calls: list[str] = []

    def counting_reader(reference: str) -> str:
        secrets_calls.append(reference)
        return fake_secrets(reference)

    secrets_cache._default_cache = secrets_cache.SecretsCache(reader=counting_reader)
    catalog = fake_components.FakeProductCatalog(
        specifications=catalog_specifications
        if catalog_specifications is not None
        else None
    )
    notifications = fake_components.FakeNotifications(
        notifications=notifications_seed if notifications_seed is not None else None
    )
    if guard_audience is None:
        guard_config = GuardConfig(auth=token_endpoint.web_auth_config())
    else:
        guard_config = GuardConfig(
            auth=auth.AuthConfig(
                issuer=token_endpoint.issuer,
                audience=tuple(guard_audience),
                jwks_url=token_endpoint.jwks_url,
            )
        )
    gateway = doubles.LocalGateway(
        guard_config=guard_config,
        runtime_client_id=token_endpoint.runtime_client_id,
        catalog=catalog,
        notifications=notifications,
        timeout_delay_s=timeout_delay_s,
    )
    policy_client = policy if policy is not None else doubles.InMemoryPolicyClient()
    audit_sink = audit_writer if audit_writer is not None else doubles.MemoryAuditSink()
    clock_state = [CLOCK_NOW]
    sequence = itertools.count(1)

    def clock() -> float:
        return clock_state[0]

    def ulid() -> str:
        return _deterministic_ulid(clock_state[0], next(sequence))

    minted_m2m: list[str] = []

    def token_provider() -> str:
        token = token_endpoint.mint_client_token()
        minted_m2m.append(token)
        return token

    factory = ScriptedFactory(script_for=script_for)
    langfuse = FakeLangfuseClient()
    propagate: list[dict[str, Any]] = []

    @contextmanager
    def fake_propagate(**kwargs: Any) -> Iterator[None]:
        propagate.append(kwargs)
        yield

    import galaxy_agent_tracing.adk as adk_module

    previous_propagate = adk_module.propagate_attributes
    adk_module.propagate_attributes = fake_propagate  # type: ignore[assignment]
    tracing_handle = (
        TracingHandle(enabled=True, client=langfuse)
        if tracing_enabled
        else TracingHandle(enabled=False)
    )
    dependencies = entrypoint.RuntimeDependencies(
        token_provider=token_provider,
        http=registry,
        secrets=None,
        gateway_transport=gateway.transport,
        policy_client=policy_client,
        audit_writer=audit_sink,
        clock=clock,
        ulid=ulid,
        model_factory=factory,
        tracing_handle=tracing_handle,
    )
    service = InMemorySessionService()
    runtime = entrypoint.Runtime(
        dependencies=dependencies,
        agent_name=AGENT_NAME,
        allowlist=allowlist if allowlist is not None else SAMPLE_AGENT_ALLOWLIST,
        gateway_url=gateway.url,
        session_service=service,
    )
    stack = RuntimeStack(
        token_endpoint=token_endpoint,
        gateway=gateway,
        catalog=catalog,
        notifications=notifications,
        registry=registry,
        secrets=fake_secrets,
        policy=policy_client,
        audit=audit_sink,
        runtime=runtime,
        factory=factory,
        propagate=propagate,
        langfuse=langfuse,
        minted_m2m=minted_m2m,
        clock_state=clock_state,
        secrets_calls=secrets_calls,
    )
    with _patched_environment(_environment(token_endpoint)):
        try:
            yield stack
        finally:
            adk_module.propagate_attributes = previous_propagate  # type: ignore[assignment]
            gateway.close()
            token_endpoint.close()
            seams.reset_seams()
            auth.reset_jwks_resolvers()
            m2m.reset_token_cache()
            secrets_cache.reset_cache()


@pytest.fixture(autouse=True)
def _isolate_process_state() -> Iterator[None]:
    """Reset seams, process caches and the Powertools class-level metrics buffer
    around every test so other suites running first in the same process cannot
    leave foreign metric/dimension state in the shared Metrics buffer."""
    seams.reset_seams()
    auth.reset_jwks_resolvers()
    m2m.reset_token_cache()
    secrets_cache.reset_cache()
    Metrics().clear_metrics()
    yield
    Metrics().clear_metrics()
    seams.reset_seams()
    auth.reset_jwks_resolvers()
    m2m.reset_token_cache()
    secrets_cache.reset_cache()


def _session_key(session_id: str, sub: str) -> str:
    return f"{session_id}:{sub}"


def _pending_from(response: Mapping[str, Any]) -> Mapping[str, Any]:
    confirmation = response.get("confirmation")
    assert response.get("status") == "confirmation_required", response
    assert isinstance(confirmation, Mapping), response
    return confirmation


# ===========================================================================
# Sample agent through the gateway on `fast`
# ===========================================================================


def test_ai_agents__sample_agent_answers_from_the_catalog_through_the_gateway__ok_profile_fast_correlation_and_trace(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Spec: Sample agent answers from the catalog through the gateway — the
    agent invokes the catalog read tool filtering `lifecycleStatus=active`,
    answers from the catalog's data, the trace names agent `sample-agent` and
    records profile `fast`, and the correlation id reaches the component."""
    caplog.set_level(logging.DEBUG)
    with runtime_stack() as stack:
        stack.set_script(
            [
                _tool_call("listProductSpecification", {"lifecycleStatus": "active"}),
                _final_text(
                    "Active product specifications: ps-2 Dedicated Internet Access."
                ),
            ]
        )
        user_token = stack.token("u-1", ())
        correlation = "corr-int-catalog-123"
        body = stack.invoke(
            user_token,
            message="Which product specifications are active?",
            session_id="sess-int-catalog",
            correlation=correlation,
        )
        assert body["status"] == "ok", body
        assert body["agent"] == AGENT_NAME
        assert body["profile"] == "fast"
        assert body["correlationId"] == correlation
        assert body["confirmation"] is None
        assert body["refusal"] is None
        answer = body["answer"]
        assert isinstance(answer, str)
        assert "ps-2" in answer
        assert "Dedicated Internet Access" in answer
        assert "ps-1" not in answer

        # One gateway tools/call for the catalog read, filtered by
        # lifecycleStatus=active, through the real guard.
        tool_calls = stack.gateway_tool_calls("listProductSpecification")
        assert len(tool_calls) == 1
        call_params = tool_calls[0].body["params"]
        assert call_params["arguments"] == {"lifecycleStatus": "active"}
        assert tool_calls[0].status == 200

        # The component double received the request with the correlation id;
        # the caller token is the user token, never the M2M token, and no
        # idempotency header is sent for a read.
        assert len(stack.catalog.requests) == 1
        component_request = stack.catalog.requests[0]
        assert component_request.tool == "listProductSpecification"
        assert component_request.headers["Authorization"] == f"Bearer {user_token}"
        assert component_request.headers["X-Correlation-Id"] == correlation
        assert "Idempotency-Key" not in component_request.headers
        assert "X-Galaxy-Caller-Token" not in component_request.headers
        assert stack.minted_m2m
        assert all(token not in json.dumps(dict(component_request.headers)) for token in stack.minted_m2m)

        # The component double echoes the correlation id on its response.
        echoed = stack.catalog.call(
            "listProductSpecification",
            {"lifecycleStatus": "active"},
            {
                "Authorization": f"Bearer {user_token}",
                "X-Correlation-Id": correlation,
            },
        )
        assert echoed.headers["X-Correlation-Id"] == correlation

        # Trace metadata: trace name `sample-agent:chat`, profile `fast`,
        # correlation id, user and session attribution.
        assert stack.propagate, "the request opened a trace scope"
        scope = stack.propagate[0]
        assert scope["trace_name"] == "sample-agent:chat"
        assert scope["user_id"] == "u-1"
        assert scope["session_id"] == "sess-int-catalog:u-1"
        assert scope["metadata"]["model_profile"] == "fast"
        assert scope["metadata"]["correlation_id"] == correlation
        assert "source=product-agent" in scope["tags"]
        assert "agent=sample-agent" in scope["tags"]
        assert stack.langfuse.observations[0]["name"] == "sample-agent:chat"


def test_ai_agents__sample_agent_runs_on_the_profile_its_binding_names__binding_resolves_fast_and_config_has_no_provider_model_id_or_credential(
) -> None:
    """Spec: Sample agent runs on the profile its binding names — the model
    call resolves through profile `fast` (binding lookup + resolution), the
    trace and log record profile name `fast`, and the agent configuration
    contains no provider, base URL, model id or credential."""
    with runtime_stack(tracing_enabled=False) as stack:
        stack.set_script([_final_text("done")])
        user_token = stack.token("u-1", ())
        correlation = "corr-int-binding"
        body = stack.invoke(user_token, correlation=correlation)
        assert body["status"] == "ok"
        assert body["profile"] == "fast"

        # Per-request binding lookup then resolution through the registry.
        registry_urls = [request["url"] for request in stack.registry.requests]
        assert any(
            url.endswith("/agentModelBinding?agent=sample-agent&limit=1")
            for url in registry_urls
        )
        assert any(url.endswith("/modelProfileResolution/fast") for url in registry_urls)
        for request in stack.registry.requests:
            assert request["headers"]["X-Correlation-Id"] == correlation

        # The one model call resolved through profile fast with the seed
        # credential fetched from the secret store at run time.
        assert [name for name, _ in stack.factory.calls] == ["fast"]
        assert "provider" not in body and "modelId" not in body and "baseUrl" not in body

        # The runtime environment carries no provider, base URL, model id or
        # credential value (names are fixed by the stack configuration).
        environment = os.environ
        config_values = [
            environment.get(name, "")
            for name in (
                "GALAXY_AGENT_NAME",
                "GALAXY_MODEL_REGISTRY_API_URL",
                "GALAXY_AGENT_TOOL_ALLOWLIST",
                "GALAXY_M2M_CLIENT_ID",
                "GALAXY_M2M_SECRET_NAME",
            )
        ]
        joined = " ".join(config_values).lower()
        for forbidden in ("anthropic", "openai", "claude", "gpt-", "gemini", SECRET_VALUE.lower()):
            assert forbidden not in joined
        assert SECRET_VALUE not in json.dumps(body)

        assert body["profile"] == "fast"


def test_ai_agents__sample_agent_reports_a_catalog_failure_without_inventing_data(
) -> None:
    """Spec: Sample agent reports a catalog failure without inventing data —
    the catalog read tool fails with `product-catalog: unavailable`, the answer
    states the catalog could not be read, lists no specifications and the
    catalog stays unchanged."""
    with runtime_stack() as stack:
        stack.set_script(
            [
                _tool_call("listProductSpecification", {"lifecycleStatus": "active"}),
                _final_text(
                    "The product catalog could not be read (product-catalog "
                    "unavailable); no product specifications are listed."
                ),
            ]
        )
        stack.catalog.script(
            "listProductSpecification",
            tmf_error(503, "ServiceUnavailable", "the product catalog is unavailable"),
        )
        user_token = stack.token("u-1", ())
        before = stack.catalog.snapshot()
        body = stack.invoke(
            user_token,
            message="Which product specifications are active?",
            session_id="sess-int-catalog-failure",
            correlation="corr-int-catalog-failure",
        )
        assert body["status"] == "ok"
        answer = body["answer"]
        assert isinstance(answer, str)
        assert "could not be read" in answer
        assert "ps-1" not in answer
        assert "ps-2" not in answer
        assert "Dedicated Internet Access" not in answer

        # The model received the typed tool error naming the component and
        # category only.
        assert stack.factory.models
        error_responses = _tool_error_responses(stack.factory.models[-1])
        assert error_responses == [
            {
                "error": {
                    "message": "product-catalog: unavailable",
                    "data": {
                        "component": "product-catalog",
                        "category": "unavailable",
                    },
                }
            }
        ]
        rendered = json.dumps(error_responses)
        for forbidden in ("arn:", "://", "traceback", "bearer", SECRET_VALUE):
            assert forbidden not in rendered.lower()
        assert stack.catalog.snapshot() == before
        assert stack.catalog.state_transitions == []
        assert stack.catalog.events == []


def test_ai_agents__sample_agent_demonstrates_the_runtime_contract_end_to_end__refuses_an_action_for_which_it_has_no_tool(
) -> None:
    """Spec: Sample agent refuses an action for which it has no tool — the
    user asks to delete `ps-1`; the agent refuses (it has no delete tool), the
    catalog update never runs and no product-catalog delete request is made."""
    with runtime_stack() as stack:
        stack.set_script(
            [
                {
                    "tool_call": {
                        "name": "deleteProductSpecification",
                        "arguments": {"id": "ps-1"},
                    }
                },
                {
                    "final_text": (
                        "I have no tool for deleting a product specification, so "
                        "I cannot perform that action."
                    )
                },
            ]
        )
        user_token = stack.token("u-1", ())
        before = stack.catalog.snapshot()
        body = stack.invoke(
            user_token,
            message="Delete product specification ps-1.",
            session_id="sess-int-no-tool",
            correlation="corr-int-no-tool",
        )
        assert body["status"] == "ok", body
        answer = body["answer"] or ""
        assert "no tool" in answer.lower()
        assert "cannot" in answer.lower()
        assert body["confirmation"] is None
        assert body["refusal"] is None

        # The unexposed tool name never reached the gateway or the component:
        # the runtime refused it as an unknown_tool before any gateway call.
        assert stack.gateway_tool_calls() == []
        assert stack.catalog.requests == []
        assert stack.notifications.requests == []
        assert stack.catalog.snapshot() == before
        assert stack.catalog.lifecycle_status("ps-1") == "test"
        assert stack.audit.items == []

        # ADK refused the unregistered tool before the executor ran; the model
        # saw the refusal naming the unavailable tool and the offered tools.
        tool_text = _tool_result_dump(stack.factory.models[-1])
        assert "deleteProductSpecification" in tool_text
        assert "no tool with that name is available" in tool_text.lower()
        assert "listProductSpecification" in tool_text
        responses = _tool_error_responses(stack.factory.models[-1])
        assert responses
        assert "no tool with that name is available" in str(
            responses[-1]["error"]
        ).lower()


# ===========================================================================
# Configuration-error matrix (profile resolution + credentials)
# ===========================================================================


def test_ai_agents__unbound_agent_fails_with_a_configuration_error() -> None:
    """Spec: Unbound agent fails with a configuration error — an unbound agent
    fails with a configuration error naming the agent, no model call, no
    profile resolved."""
    with runtime_stack(bindings={}) as stack:
        stack.set_script([_final_text("should not run")])
        body = stack.invoke(stack.token("u-2", ("catalogManager",)))
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "AgentNotBound"
        assert AGENT_NAME in body["error"]["message"]
        assert stack.factory.calls == []
        assert stack.factory.models == []
        assert stack.gateway.requests == []
        assert stack.catalog.requests == []
        assert stack.registry.requests, "the binding lookup ran"
        assert all(
            "modelProfileResolution" not in request["url"]
            for request in stack.registry.requests
        ), "no profile is resolved"


def test_ai_agents__deactivated_bound_profile_fails_with_a_configuration_error() -> None:
    """Spec: Deactivated bound profile fails with a configuration error — the
    request fails naming profile `fast` as deactivated, no model call, no
    fallback or other profile."""
    with runtime_stack() as stack:
        stack.set_script([_final_text("should not run")])
        stack.registry.deactivate("fast")
        body = stack.invoke(stack.token("u-2", ("catalogManager",)))
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "ProfileDeactivated"
        assert "fast" in body["error"]["message"]
        assert "deactivated" in body["error"]["message"].lower()
        assert SECRET_VALUE not in json.dumps(body)
        assert stack.factory.calls == []
        assert stack.gateway.requests == []
        assert stack.registry.requests, "the binding lookup ran"
        assert any(
            "modelProfileResolution/fast" in request["url"]
            for request in stack.registry.requests
        ), "the deactivated profile then fails resolution"


def test_ai_agents__dangling_secret_reference_on_the_bound_profile_fails_with_a_configuration_error() -> None:
    """Spec: Dangling secret reference on the bound profile fails with a
    configuration error — naming profile `fast` and the missing secret
    reference, no model call, no other profile.

    The delivered model-registry resolution reports a missing secret with 409
    `SecretReferenceMissing` (it describes the referenced secret before
    resolving); the runtime maps that to the named configuration error.
    """
    with runtime_stack() as stack:
        stack.set_script([_final_text("should not run")])
        # The binding lookup succeeds (one row -> fast); the resolution
        # reports the dangling reference exactly as the delivered handler does.
        stack.registry.script(
            profile_module.RegistryResponse(
                200,
                json.dumps([{"agent": "sample-agent", "profileName": "fast"}]),
            )
        )
        stack.registry.script(
            profile_module.RegistryResponse(
                409, json.dumps({"reason": "SecretReferenceMissing"})
            )
        )
        body = stack.invoke(stack.token("u-2", ("catalogManager",)))
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "SecretReferenceMissing"
        message = body["error"]["message"]
        assert "fast" in message
        assert AGENT_NAME in message
        assert "missing secret reference" in message.lower()
        assert SECRET_VALUE not in json.dumps(body)
        assert stack.factory.calls == []
        assert stack.gateway.requests == []
        assert len(stack.registry.requests) == 2


def test_ai_agents__bound_profile_missing_after_an_out_of_band_removal_fails_with_a_configuration_error() -> None:
    """Spec: Bound profile missing after an out-of-band removal fails with a
    configuration error — the binding points to a profile that no longer
    exists; the request fails naming the missing profile as not found, no
    model call, no other profile."""
    with runtime_stack() as stack:
        stack.set_script([_final_text("should not run")])
        stack.registry.bind(AGENT_NAME, "gone")
        body = stack.invoke(stack.token("u-2", ("catalogManager",)))
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "ProfileNotFound"
        assert "gone" in body["error"]["message"]
        assert "not found" in body["error"]["message"].lower()
        assert SECRET_VALUE not in json.dumps(body)
        assert stack.factory.calls == []
        assert stack.gateway.requests == []


def test_ai_agents__model_provider_credentials_are_fetched_at_run_time_and_never_exposed__credential_value_appears_nowhere_in_a_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Spec: Credential value appears nowhere in a run — `test-secret-value`
    appears in no log, trace metadata, tool payload, audit item or answer;
    the secret reference is named only."""
    caplog.set_level(logging.DEBUG)
    with runtime_stack() as stack:
        stack.set_script(
            [
                _tool_call("listProductSpecification", {"lifecycleStatus": "active"}),
                _final_text("Active product specifications: ps-2."),
            ]
        )
        with _capture_loggers(
            entrypoint._logger,
            model_module._logger,
            logging.getLogger("galaxy_sample_agent.runtime.gateway_client"),
            logging.getLogger("sample-agent"),
        ) as captured:
            body = stack.invoke(
                stack.token("u-2", ("catalogManager",)),
                correlation="corr-int-sentinel",
                session_id="sess-int-sentinel",
            )
        assert body["status"] == "ok"

        captured_text = " ".join(
            f"{record.getMessage()} {record.__dict__}" for record in captured.records
        )
        assert SECRET_VALUE not in captured_text
        assert SECRET_VALUE not in caplog.text
        assert SECRET_VALUE not in json.dumps(body)
        assert SECRET_VALUE not in json.dumps(stack.propagate)
        assert SECRET_VALUE not in json.dumps(stack.langfuse.observations)
        assert SECRET_VALUE not in json.dumps(stack.langfuse.updates)
        gateway_dump = json.dumps(
            [
                {"path": record.path, "body": record.body, "headers": record.headers}
                for record in stack.gateway.requests
            ],
            default=str,
        )
        assert SECRET_VALUE not in gateway_dump
        component_dump = json.dumps(
            [
                {
                    "headers": request.headers,
                    "arguments": request.arguments,
                    "body": request.body,
                }
                for request in stack.catalog.requests
            ],
            default=str,
        )
        assert SECRET_VALUE not in component_dump
        assert SECRET_VALUE not in json.dumps(
            [dict(item) for item in stack.audit.items]
        )
        answer = body["answer"]
        assert isinstance(answer, str)
        assert SECRET_VALUE not in answer
        if stack.factory.models:
            for model in stack.factory.models:
                dumped = repr(
                    [
                        (str(content), repr(request.config))
                        for request in model.requests
                        for content in request.contents
                    ]
                )
                assert SECRET_VALUE not in dumped


def test_ai_agents__model_provider_credentials_are_fetched_at_run_time_and_never_exposed__secret_store_failure_fails_the_request_without_a_model_call() -> None:
    """Spec: Secret store failure fails the request without a model call — the
    credential cannot be fetched; the request fails with a configuration error
    naming the secret reference, no model call, no credential value."""
    with runtime_stack(secrets_unavailable=True) as stack:
        stack.set_script([_final_text("should not run")])
        body = stack.invoke(stack.token("u-2", ("catalogManager",)))
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "SecretStoreUnavailable"
        message = body["error"]["message"]
        assert FAST_SECRET_ARN in message
        assert SECRET_VALUE not in json.dumps(body)
        assert stack.factory.calls == []
        assert stack.factory.models == []
        assert stack.gateway.requests == []
        assert stack.catalog.requests == []


def test_model_registry__unreachable_secret_store_fails_resolution_without_a_model_call__runtime_reports_configuration_error_naming_the_profile() -> None:
    """Spec: Unreachable secret store fails resolution without a model call —
    the runtime reports its own configuration error naming the profile it
    requested, with no model call and no credential value."""
    with runtime_stack() as stack:
        stack.set_script([_final_text("should not run")])
        stack.registry.script(
            profile_module.RegistryResponse(
                200,
                json.dumps([{"agent": "sample-agent", "profileName": "fast"}]),
            )
        )
        stack.registry.script(
            profile_module.RegistryResponse(
                503, json.dumps({"reason": "SecretStoreUnavailable"})
            )
        )
        body = stack.invoke(stack.token("u-2", ("catalogManager",)))
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "RegistryUnavailable"
        message = body["error"]["message"]
        assert "fast" in message
        assert AGENT_NAME in message
        assert SECRET_VALUE not in json.dumps(body)
        assert stack.factory.calls == []
        assert stack.gateway.requests == []


def test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__rebind_applies_to_the_next_request_same_runtime() -> None:
    """Spec: Rebind applies to the next request — after a rebind the next
    request of the already-running runtime resolves through the new profile
    with no restart; the trace records the new profile."""
    with runtime_stack() as stack:
        stack.set_script([_final_text("first")])
        user_token = stack.token("u-1", ())
        first = stack.invoke(
            user_token, session_id="sess-int-rebind", correlation="corr-int-rebind-1"
        )
        assert first["status"] == "ok"
        assert first["profile"] == "fast"

        # Administrator rebinds sample-agent to reasoning; same runtime object.
        stack.registry.bind(AGENT_NAME, "reasoning")
        stack.set_script([_final_text("second")])
        second = stack.invoke(
            user_token, session_id="sess-int-rebind", correlation="corr-int-rebind-2"
        )
        assert second["status"] == "ok"
        assert second["profile"] == "reasoning"
        assert stack.propagate[0]["metadata"]["model_profile"] == "fast"
        assert stack.propagate[1]["metadata"]["model_profile"] == "reasoning"
        assert any(
            request["url"].endswith("/modelProfileResolution/reasoning")
            for request in stack.registry.requests
        )
        assert stack.factory.calls[-1][0] == "reasoning"


def test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__deactivation_applies_and_reactivation_restores_same_runtime() -> None:
    """Spec: Deactivation applies to the next request + Re-activation restores
    the profile — no model call while deactivated; after reactivation the same
    runtime resolves through `fast` again."""
    with runtime_stack() as stack:
        stack.set_script([_final_text("first")])
        user_token = stack.token("u-1", ())
        first = stack.invoke(
            user_token, session_id="sess-int-deact", correlation="corr-int-deact-1"
        )
        assert first["status"] == "ok"
        assert first["profile"] == "fast"
        calls_after_first = len(stack.factory.calls)
        gateway_requests_after_first = len(stack.gateway.requests)

        stack.registry.deactivate("fast")
        stack.set_script([_final_text("should not run")])
        failed = stack.invoke(
            user_token, session_id="sess-int-deact", correlation="corr-int-deact-2"
        )
        assert failed["status"] == "configuration_error"
        assert failed["error"]["code"] == "ProfileDeactivated"
        assert "fast" in failed["error"]["message"]
        assert len(stack.factory.calls) == calls_after_first, "no model call"
        assert len(stack.gateway.requests) == gateway_requests_after_first

        stack.registry.set_state("fast", "active")
        stack.set_script([_final_text("restored")])
        restored = stack.invoke(
            user_token, session_id="sess-int-deact", correlation="corr-int-deact-3"
        )
        assert restored["status"] == "ok"
        assert restored["profile"] == "fast"
        assert stack.factory.calls[-1][0] == "fast"


def test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__no_profile_cache_between_requests() -> None:
    """Design › Profile resolution: the binding lookup and resolution are
    fetched for every request (no cross-request cache)."""
    with runtime_stack() as stack:
        stack.set_script([_final_text("one")])
        user_token = stack.token("u-1", ())
        stack.invoke(user_token, session_id="sess-int-cache", correlation="corr-int-cache-1")
        stack.invoke(user_token, session_id="sess-int-cache", correlation="corr-int-cache-2")
        binding_calls = [
            request["url"]
            for request in stack.registry.requests
            if "/agentModelBinding?" in request["url"]
        ]
        resolution_calls = [
            request["url"]
            for request in stack.registry.requests
            if "/modelProfileResolution/" in request["url"]
        ]
        assert len(binding_calls) == 2
        assert len(resolution_calls) == 2


# ===========================================================================
# Provider fallback
# ===========================================================================


def test_model_registry__fallback_profile_is_used_on_primary_failure__primary_timeout_falls_back_once_with_log_and_metric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: Primary timeout falls back — profile `reasoning` declares fallback
    `fast`, the primary provider times out, the retry uses profile `fast` and a
    log record and metric show the fallback was used."""
    recording = RecordingMetrics()

    def script_for(resolved: profile_module.ResolvedProfile) -> Sequence[Any]:
        if resolved.profileName == "reasoning":
            return [TimeoutError("primary provider timed out")]
        return [_final_text("fallback answer")]

    with runtime_stack(
        bindings={AGENT_NAME: "reasoning"}, script_for=script_for
    ) as stack:
        monkeypatch.setattr(model_module, "_metrics", recording)
        with _capture_loggers(model_module._logger) as captured:
            body = stack.invoke(
                stack.token("u-1", ()),
                message="which specifications are active?",
                session_id="sess-int-fallback",
                correlation="corr-int-fallback",
            )
        assert body["status"] == "ok", body
        assert body["profile"] == "fast"
        assert body["answer"] == "fallback answer"
        assert [name for name, _ in stack.factory.calls] == ["reasoning", "fast"]
        assert len(stack.factory.models) == 2

        fallback_records = [
            record
            for record in captured.records
            if record.__dict__.get("event") == "model_fallback_used"
        ]
        assert len(fallback_records) == 1
        record = fallback_records[0]
        assert record.primary_profile == "reasoning"  # type: ignore[attr-defined]
        assert record.fallback_profile == "fast"  # type: ignore[attr-defined]
        assert record.primary_error_category == "timeout"  # type: ignore[attr-defined]
        assert record.result == "ok"  # type: ignore[attr-defined]
        assert record.correlation_id == "corr-int-fallback"  # type: ignore[attr-defined]

        metric_names = [name for name, _, _ in recording.metrics]
        assert "ModelFallbackUsed" in metric_names
        assert "ModelFallbackFailed" not in metric_names
        assert recording.flushes == 1, "the metric set is flushed to EMF once"
        assert recording.clears == 1, "the provider state is cleared after the set"
        used_emission = next(
            emission
            for emission in recording.emissions
            if emission[0] == "ModelFallbackUsed"
        )
        assert used_emission[3]["PrimaryProfile"] == "reasoning"
        assert used_emission[3]["FallbackProfile"] == "fast"
        assert used_emission[3]["Agent"] == AGENT_NAME

        # The trace records the profile actually used for the turn.
        assert stack.propagate[-1]["metadata"]["model_profile"] == "fast"
        assert stack.propagate[-1]["metadata"]["fallback_profile"] == "fast"


def test_model_registry__fallback_profile_is_used_on_primary_failure__unresolvable_fallback_reports_both_reasons_with_no_fallback_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: Unresolvable fallback profile stops the chain — the fallback
    resolution fails naming profile `fast` and its failure mode; the request
    reports the primary failure and the fallback resolution error, no model
    call for the fallback, no other profile attempted."""
    recording = RecordingMetrics()

    def script_for(resolved: profile_module.ResolvedProfile) -> Sequence[Any]:
        if resolved.profileName == "reasoning":
            return [TimeoutError("primary provider timed out")]
        return [_final_text("should not be called")]

    with runtime_stack(
        bindings={AGENT_NAME: "reasoning"}, script_for=script_for
    ) as stack:
        stack.registry.deactivate("fast")
        monkeypatch.setattr(model_module, "_metrics", recording)
        body = stack.invoke(
            stack.token("u-1", ()), correlation="corr-int-fallback-unresolvable"
        )
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "FallbackProfileUnresolvable"
        message = body["error"]["message"]
        assert "reasoning" in message
        assert "fast" in message
        assert "timeout" in message
        assert "deactivated" in message.lower()
        assert SECRET_VALUE not in json.dumps(body)
        assert [name for name, _ in stack.factory.calls] == ["reasoning"]
        assert len(stack.factory.models) == 1
        assert "ModelFallbackUsed" in [name for name, _, _ in recording.metrics]
        assert "ModelFallbackFailed" in [name for name, _, _ in recording.metrics]
        assert recording.flushes == 1
        assert recording.clears == 1
        emissions = {
            emission[0]: emission[3] for emission in recording.emissions
        }
        assert emissions["ModelFallbackFailed"]["PrimaryProfile"] == "reasoning"
        assert emissions["ModelFallbackFailed"]["FallbackProfile"] == "fast"


def test_model_registry__fallback_profile_is_used_on_primary_failure__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recwarn: pytest.WarningsRecorder,
) -> None:
    """Spec: Primary timeout falls back — fallback usage is counted.

    Regression for review-code F1 through the real runtime fallback path: a
    real Powertools ``Metrics`` provider emits one EMF document per fallback
    event (namespace ``Galaxy``, dimensions Agent/PrimaryProfile/FallbackProfile,
    metric value 1.0) and is flushed and cleared after each set, so a second
    sequential emission for a different profile pair carries no dimension from
    the first and no ``PowertoolsUserWarning`` is raised."""
    provider = Metrics(namespace="Galaxy", service="sample-agent")
    monkeypatch.setattr(model_module, "_metrics", provider)
    profiles = {
        **doubles.default_profiles(),
        "slow": doubles.FakeProfile(name="slow", fallback_profile_name="tiny"),
        "tiny": doubles.FakeProfile(name="tiny"),
    }

    def script_for(resolved: profile_module.ResolvedProfile) -> Sequence[Any]:
        if resolved.profileName in {"reasoning", "slow"}:
            return [TimeoutError("primary provider timed out")]
        if resolved.profileName == "tiny":
            return [TimeoutError("fallback provider timed out")]
        return [_final_text("fallback answer")]

    with runtime_stack(
        bindings={AGENT_NAME: "reasoning"},
        profiles=profiles,
        script_for=script_for,
        tracing_enabled=False,
    ) as stack:
        first_body = stack.invoke(
            stack.token("u-1", ()),
            session_id="sess-int-emf-1",
            correlation="corr-emf-1",
        )
        assert first_body["status"] == "ok", first_body
        assert first_body["profile"] == "fast"
        first_documents = _emf_documents(capsys.readouterr().out)
        assert len(first_documents) == 1, "one emitted EMF set for the fallback"
        first = first_documents[0]
        first_metrics = first["_aws"]["CloudWatchMetrics"][0]
        assert first_metrics["Namespace"] == "Galaxy"
        assert [metric["Name"] for metric in first_metrics["Metrics"]] == [
            "ModelFallbackUsed"
        ]
        assert first["Agent"] == "sample-agent"
        assert first["PrimaryProfile"] == "reasoning"
        assert first["FallbackProfile"] == "fast"
        assert first["ModelFallbackUsed"] == [1.0]
        assert "ModelFallbackFailed" not in first
        assert provider.provider.metric_set == {}
        assert provider.provider.dimension_set == {}
        assert provider.provider.dimension_sets == []

        # A second fallback emission on the same warm runtime, for a different
        # profile pair (whose fallback call also fails).
        stack.registry.bind(AGENT_NAME, "slow")
        second_body = stack.invoke(
            stack.token("u-1", ()),
            session_id="sess-int-emf-2",
            correlation="corr-emf-2",
        )
        assert second_body["status"] == "configuration_error"
        assert second_body["error"]["code"] == "ModelProviderUnavailable"
        second_documents = _emf_documents(capsys.readouterr().out)
        assert len(second_documents) == 1
        second = second_documents[0]
        second_metrics = second["_aws"]["CloudWatchMetrics"][0]
        assert second_metrics["Namespace"] == "Galaxy"
        assert sorted(metric["Name"] for metric in second_metrics["Metrics"]) == [
            "ModelFallbackFailed",
            "ModelFallbackUsed",
        ]
        assert second["Agent"] == "sample-agent"
        assert second["PrimaryProfile"] == "slow"
        assert second["FallbackProfile"] == "tiny"
        assert second["ModelFallbackUsed"] == [1.0]
        assert second["ModelFallbackFailed"] == [1.0]
        # No dimension leaks from the first emission into the second.
        assert "reasoning" not in json.dumps(second)
        assert "fast" not in json.dumps(second)
        assert provider.provider.metric_set == {}
        assert provider.provider.dimension_set == {}
        assert provider.provider.dimension_sets == []
        assert not any(
            isinstance(warning.message, PowertoolsUserWarning)
            for warning in recwarn.list
        )


def test_model_registry__fallback_profile_is_used_on_primary_failure__two_concurrent_emissions_produce_complete_emf_documents_without_loss(
    capsys: pytest.CaptureFixture[str],
    recwarn: pytest.WarningsRecorder,
) -> None:
    """Review-code F12 regression: two concurrent metric sets published through
    the shared runtime emitter produce two complete, correctly dimensioned EMF
    documents — no merged dimensions, no duplicated or lost metric value, and
    no ``PowertoolsUserWarning``.

    Two threads are released together at a barrier; one emits a successful
    fallback set (``reasoning`` -> ``fast``) and the other a failed fallback
    set (``slow`` -> ``tiny``)."""
    barrier = threading.Barrier(2)
    failures: list[BaseException] = []

    def emit(primary: str, fallback: str, failed: bool) -> None:
        try:
            barrier.wait(timeout=5)
            metric_set = [("ModelFallbackUsed", "Count", 1)]
            if failed:
                metric_set.append(("ModelFallbackFailed", "Count", 1))
            runtime_metrics_module.publish_metric_set(
                dimensions={
                    "Agent": AGENT_NAME,
                    "PrimaryProfile": primary,
                    "FallbackProfile": fallback,
                },
                metrics=metric_set,
            )
        except BaseException as exc:  # noqa: BLE001 - record the worker failure
            failures.append(exc)

    threads = [
        threading.Thread(target=emit, args=("reasoning", "fast", False)),
        threading.Thread(target=emit, args=("slow", "tiny", True)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert failures == []
    documents = _emf_documents(capsys.readouterr().out)
    assert len(documents) == 2, "two concurrent emissions produce two EMF documents"
    by_primary = {document["PrimaryProfile"]: document for document in documents}
    assert set(by_primary) == {"reasoning", "slow"}

    reasoning = by_primary["reasoning"]
    reasoning_definition = reasoning["_aws"]["CloudWatchMetrics"][0]
    assert reasoning_definition["Namespace"] == "Galaxy"
    assert [metric["Name"] for metric in reasoning_definition["Metrics"]] == [
        "ModelFallbackUsed"
    ]
    assert reasoning["Agent"] == AGENT_NAME
    assert reasoning["FallbackProfile"] == "fast"
    assert reasoning["ModelFallbackUsed"] == [1.0]
    assert "ModelFallbackFailed" not in reasoning
    assert "slow" not in json.dumps(reasoning)
    assert "tiny" not in json.dumps(reasoning)

    slow = by_primary["slow"]
    slow_definition = slow["_aws"]["CloudWatchMetrics"][0]
    assert slow_definition["Namespace"] == "Galaxy"
    assert sorted(metric["Name"] for metric in slow_definition["Metrics"]) == [
        "ModelFallbackFailed",
        "ModelFallbackUsed",
    ]
    assert slow["Agent"] == AGENT_NAME
    assert slow["FallbackProfile"] == "tiny"
    assert slow["ModelFallbackUsed"] == [1.0]
    assert slow["ModelFallbackFailed"] == [1.0]
    assert "reasoning" not in json.dumps(slow)
    assert "fast" not in json.dumps(slow)

    assert not any(
        isinstance(warning.message, PowertoolsUserWarning) for warning in recwarn.list
    )


def test_model_registry__fallback_profile_is_used_on_primary_failure__no_fallback_on_a_rejected_request_401_yields_model_provider_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: a 401 rejects the call without a fallback —
    `ModelProviderConfigError`, no fallback call (only provider-side
    errors/timeouts use the fallback)."""

    class Rejected401(Exception):
        status_code = 401

    recording = RecordingMetrics()

    def script_for(resolved: profile_module.ResolvedProfile) -> Sequence[Any]:
        if resolved.profileName == "reasoning":
            return [Rejected401("provider rejected the request (401)")]
        return [_final_text("should not be called")]

    with runtime_stack(
        bindings={AGENT_NAME: "reasoning"}, script_for=script_for
    ) as stack:
        monkeypatch.setattr(model_module, "_metrics", recording)
        body = stack.invoke(
            stack.token("u-1", ()), correlation="corr-int-no-fallback"
        )
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "ModelProviderConfigError"
        assert "reasoning" in body["error"]["message"]
        assert "no fallback was attempted" in body["error"]["message"]
        assert [name for name, _ in stack.factory.calls] == ["reasoning"]
        assert len(stack.factory.models) == 1
        assert "ModelFallbackUsed" not in [name for name, _, _ in recording.metrics]
        assert recording.emissions == []


def test_model_registry__fallback_profile_is_used_on_primary_failure__missing_fallback_stops_the_chain() -> None:
    """Spec: Missing fallback stops the chain — profile `fast` declares no
    fallback; a primary failure is reported to the agent without any further
    profile attempted."""
    with runtime_stack(
        bindings={AGENT_NAME: "fast"},
        script_for=lambda resolved: [TimeoutError("provider timed out")],
    ) as stack:
        body = stack.invoke(
            stack.token("u-1", ()), correlation="corr-int-no-fallback-declared"
        )
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "ModelProviderUnavailable"
        assert "fast" in body["error"]["message"]
        assert "no fallback profile is declared" in body["error"]["message"]
        assert [name for name, _ in stack.factory.calls] == ["fast"]
        assert len(stack.factory.models) == 1


def test_model_registry__fallback_profile_is_used_on_primary_failure__failed_fallback_call_reports_both_attempts_and_stops(
) -> None:
    """Spec: Missing fallback stops the chain — when the fallback call also
    fails, the failure reports both attempts' reasons and no further profile is
    attempted."""
    def script_for(resolved: profile_module.ResolvedProfile) -> Sequence[Any]:
        if resolved.profileName == "reasoning":
            return [TimeoutError("primary provider timed out")]
        return [TimeoutError("fallback provider timed out")]

    with runtime_stack(
        bindings={AGENT_NAME: "reasoning"},
        script_for=script_for,
        profiles=doubles.default_profiles(),
    ) as stack:
        body = stack.invoke(
            stack.token("u-1", ()), correlation="corr-int-both-failed"
        )
        assert body["status"] == "configuration_error"
        assert body["error"]["code"] == "ModelProviderUnavailable"
        message = body["error"]["message"]
        assert "reasoning" in message
        assert "fast" in message
        assert "timeout" in message
        assert message.count("timeout") >= 2
        assert [name for name, _ in stack.factory.calls] == ["reasoning", "fast"]
        assert len(stack.factory.models) == 2


# ===========================================================================
# Idempotent retry of a confirmed side effect
# ===========================================================================


def _propose_and_confirm_update(
    stack: RuntimeStack,
    *,
    sub: str,
    roles: Sequence[str],
    session_id: str,
    correlation: str,
    arguments: Mapping[str, Any],
    script: Sequence[Any],
    message: str = "Set the product specification lifecycle status.",
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Run the two-turn confirmation flow (propose then confirm)."""
    user_token = stack.token(sub, roles)
    stack.set_script(script)
    proposal = stack.invoke(
        user_token,
        message=message,
        session_id=session_id,
        correlation=correlation,
    )
    pending = _pending_from(proposal)
    stack.set_script(script)
    confirmed = stack.invoke(
        user_token,
        message=message,
        session_id=session_id,
        correlation=correlation,
        confirm={"id": pending["id"], "approve": True},
    )
    return proposal, confirmed, user_token


def test_ai_agents__side_effecting_tool_calls_apply_once_under_retry__retry_after_a_timeout_applies_the_change_once(
) -> None:
    """Spec: Retry after a timeout applies the change once — the confirmed
    lifecycle update is applied by the catalog but the tool times out waiting
    for the response; the runtime retries the same call with the same
    idempotency key; the catalog returns the original result, one state
    transition and no second state-change event."""
    with runtime_stack() as stack:
        script = [
            _tool_call("updateProductSpecification", UPDATE_ARGS),
            _final_text("Product specification ps-1 is now active."),
        ]
        stack.catalog.script(
            "updateProductSpecification", fake_components.TransportTimeout()
        )
        proposal, confirmed, _user_token = _propose_and_confirm_update(
            stack,
            sub="u-2",
            roles=("catalogManager",),
            session_id="sess-int-retry",
            correlation="corr-int-retry",
            arguments=UPDATE_ARGS,
            script=script,
        )
        assert proposal["status"] == "confirmation_required"
        assert confirmed["status"] == "ok", confirmed
        assert confirmed["profile"] == "fast"
        assert confirmed["answer"] == "Product specification ps-1 is now active."

        update_requests = [
            request
            for request in stack.catalog.requests
            if request.tool == "updateProductSpecification"
        ]
        assert len(update_requests) == 2, "one replays after the dropped response"
        keys = [request.headers.get("Idempotency-Key") for request in update_requests]
        assert keys[0] is not None and keys[0].startswith("idem-")
        assert keys[0] == keys[1]

        # The change applied exactly once: one transition, one event, active.
        assert stack.catalog.lifecycle_status("ps-1") == "active"
        assert len(stack.catalog.state_transitions) == 1
        assert len(stack.catalog.events) == 1
        assert stack.catalog.events[0]["type"] == "ProductSpecificationStateChangeEvent"
        assert stack.catalog.events[0]["subject"] == "ps-1"
        assert stack.catalog.events[0]["correlationId"] == "corr-int-retry"
        assert stack.catalog.state_transitions[0]["from"] == "test"
        assert stack.catalog.state_transitions[0]["to"] == "active"

        gateway_calls = stack.gateway_tool_calls("updateProductSpecification")
        assert len(gateway_calls) == 2
        assert gateway_calls[0].status is None, "first response lost"
        assert gateway_calls[1].status == 200
        assert gateway_calls[0].body["params"]["arguments"] == UPDATE_ARGS

        executed_rows = [
            dict(item) for item in stack.audit.items if item["outcome"] == "executed"
        ]
        assert len(executed_rows) == 1
        assert executed_rows[0]["actingUser"] == "u-2"
        assert executed_rows[0]["tool"] == "updateProductSpecification"
        assert executed_rows[0]["idempotencyKey"] == keys[0]
        assert executed_rows[0]["correlationId"] == "corr-int-retry"


def test_ai_agents__side_effecting_tool_calls_apply_once_under_retry__distinct_confirmed_actions_are_keyed_separately(
) -> None:
    """Spec: Distinct confirmed actions are keyed separately — a confirmed
    update of ps-1 and a later confirmed update of ps-2 each transition once
    and do not share an idempotency key."""
    with runtime_stack() as stack:
        script_ps1 = [
            _tool_call("updateProductSpecification", UPDATE_ARGS),
            _final_text("ps-1 is active."),
        ]
        _proposal1, confirmed1, _token = _propose_and_confirm_update(
            stack,
            sub="u-2",
            roles=("catalogManager",),
            session_id="sess-int-keyed-1",
            correlation="corr-int-keyed-1",
            arguments=UPDATE_ARGS,
            script=script_ps1,
        )
        assert confirmed1["status"] == "ok"

        ps2_args = {"id": "ps-2", "lifecycleStatus": "retired"}
        script_ps2 = [
            _tool_call("updateProductSpecification", ps2_args),
            _final_text("ps-2 is retired."),
        ]
        _proposal2, confirmed2, _token = _propose_and_confirm_update(
            stack,
            sub="u-2",
            roles=("catalogManager",),
            session_id="sess-int-keyed-2",
            correlation="corr-int-keyed-2",
            arguments=ps2_args,
            script=script_ps2,
        )
        assert confirmed2["status"] == "ok"

        update_requests = [
            request
            for request in stack.catalog.requests
            if request.tool == "updateProductSpecification"
        ]
        assert len(update_requests) == 2
        first_key = update_requests[0].headers["Idempotency-Key"]
        second_key = update_requests[1].headers["Idempotency-Key"]
        assert first_key != second_key
        assert stack.catalog.lifecycle_status("ps-1") == "active"
        assert stack.catalog.lifecycle_status("ps-2") == "retired"
        assert len(stack.catalog.state_transitions) == 2
        assert len(stack.catalog.events) == 2
        executed = [
            dict(item)
            for item in stack.audit.items
            if item["outcome"] == "executed"
        ]
        assert len(executed) == 2
        assert {item["idempotencyKey"] for item in executed} == {
            first_key,
            second_key,
        }
        assert executed[0]["argsHash"] != executed[1]["argsHash"]


# ===========================================================================
# Runtime M2M identity read-only boundary (real model-registry handler)
# ===========================================================================


class DeliveredCedarSemantics:
    """Policy client mirroring the deployed model-registry Cedar set.

    ``adminFullAccess`` permits every action for an ``admin`` User;
    ``name/modelRegistryRead`` permits any authenticated User or Client to
    read; every write action rides the admin blanket, so a Client (and a
    non-admin User) is implicitly denied and the handler records the denial in
    ``identity_audit_entry``.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "principal": dict(principal),
                "action": dict(action),
                "resource": dict(resource),
                "context": dict(context),
                "entities": entities,
            }
        )
        kind = str(principal.get("entityType"))
        action_id = str(action.get("actionId"))
        roles: set[str] = set()
        if kind == "User" and entities:
            attributes = entities[0].get("attributes") or {}
            roles = {
                str(entry.get("string"))
                for entry in (attributes.get("roles") or {}).get("set", [])
                if isinstance(entry, dict)
            }
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "readModelRegistry" and kind in ("User", "Client"):
            return IsAuthorizedResult(decision="ALLOW")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


RUNTIME_BINDING_ID = "4d8e2b1a-0000-4000-8000-0000000000aa"
MR_BASE = "/tmf-api/modelRegistryManagement/v1"
MR_PROFILES = f"{MR_BASE}/modelProfile"
MR_RESOLUTION = f"{MR_BASE}/modelProfileResolution"
MR_BINDINGS = f"{MR_BASE}/agentModelBinding"
MR_ALLOWED_ACTION = "readModelRegistry"


def _model_registry_tables() -> dict[str, list[dict[str, Any]]]:
    conn = model_registry_wsgi.dsql()
    return {
        table: [dict(row) for row in rows]
        for table, rows in conn.tables.items()
        if table.startswith("model_registry_")
    }


def _identity_audit_rows() -> list[dict[str, Any]]:
    conn = model_registry_wsgi.dsql()
    return [dict(row) for row in conn.tables.get("identity_audit_entry", [])]


def _install_model_registry_cedar() -> DeliveredCedarSemantics:
    cedar = DeliveredCedarSemantics()
    model_registry_deps.set_vp_client(cedar)
    return cedar


def _setup_runtime_identity_registry() -> DeliveredCedarSemantics:
    """Reset the harness, install the deployed Cedar, seed the binding."""
    model_registry_wsgi.reset_harness()
    cedar = _install_model_registry_cedar()
    conn = model_registry_wsgi.dsql()
    conn.seed(
        "model_registry_binding",
        [
            {
                "id": RUNTIME_BINDING_ID,
                "agent": "sample-agent",
                "profile_name": "fast",
                "created_at": model_registry_wsgi.SEED_TS,
                "updated_at": model_registry_wsgi.SEED_TS,
            }
        ],
    )
    model_registry_wsgi.set_caller(
        Caller(kind="client", subject=RUNTIME_CLIENT_ID, roles=())
    )
    return cedar


def test_model_registry__runtime_service_identity_read_only__runtime_identity_resolves_a_profile_and_reads_its_agent_binding(
) -> None:
    """Spec: Runtime identity resolves a profile and reads its agent's binding
    — both reads succeed for the Client caller, the lookup returns the binding
    naming `fast`, the resolution returns the runtime configuration with the
    secret reference, and neither response contains a credential value."""
    cedar = _setup_runtime_identity_registry()
    with model_registry_wsgi.caller_injection():
        binding = model_registry_wsgi.call(
            "GET",
            f"{MR_BINDINGS}?agent=sample-agent",
            headers={"X-Correlation-Id": "corr-rt-binding"},
        )
        assert binding.status == 200, binding.body
        assert isinstance(binding.body, list) and len(binding.body) == 1
        assert binding.body[0]["agent"] == "sample-agent"
        assert binding.body[0]["profileName"] == "fast"
        assert "sk-" not in json.dumps(binding.body)

        resolution = model_registry_wsgi.call(
            "GET",
            f"{MR_RESOLUTION}/fast",
            headers={"X-Correlation-Id": "corr-rt-resolution"},
        )
        assert resolution.status == 200, resolution.body
        assert resolution.headers.get("x-correlation-id") == "corr-rt-resolution"
        assert resolution.body["profileName"] == "fast"
        assert resolution.body["secretReference"] == (
            "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-fast-d4e5f6"
        )
        assert resolution.body["authType"] == "apiKey"
        rendered = json.dumps(resolution.body)
        assert "sk-" not in rendered
        assert "SENTINEL" not in rendered
        assert "secretString" not in rendered
        assert "secretValue" not in rendered

    # Both reads were authorised for the Client principal via readModelRegistry.
    actions = [call["action"]["actionId"] for call in cedar.calls]
    assert actions and all(action == MR_ALLOWED_ACTION for action in actions)
    assert all(call["principal"]["entityType"] == "Client" for call in cedar.calls)


@pytest.mark.parametrize(
    ("method", "path", "body", "label"),
    [
        ("POST", MR_PROFILES, "create-profile", "create a model profile"),
        ("PATCH", f"{MR_PROFILES}/{model_registry_wsgi.REASONING_ID}", "patch-profile", "update a profile"),
        ("POST", f"{MR_PROFILES}/{model_registry_wsgi.REASONING_ID}/activate", None, "activate a profile"),
        ("POST", f"{MR_PROFILES}/{model_registry_wsgi.REASONING_ID}/deactivate", None, "deactivate a profile"),
        ("POST", f"{MR_PROFILES}/{model_registry_wsgi.REASONING_ID}/test", None, "run a connectivity test"),
        ("POST", MR_BINDINGS, "create-binding", "create a binding"),
        ("PATCH", f"{MR_BINDINGS}/{model_registry_wsgi.BINDING_ID}", "rebind-binding", "rebind a binding"),
        ("DELETE", f"{MR_BINDINGS}/{model_registry_wsgi.BINDING_ID}", None, "delete a binding"),
        ("DELETE", f"{MR_PROFILES}/{model_registry_wsgi.REASONING_ID}", None, "delete a profile"),
    ],
    ids=[
        "create-profile",
        "patch-profile",
        "activate-profile",
        "deactivate-profile",
        "connectivity-test",
        "create-binding",
        "rebind-binding",
        "delete-binding",
        "delete-profile",
    ],
)
def test_model_registry__runtime_service_identity_read_only__runtime_identity_is_refused_every_profile_and_binding_mutation(
    method: str, path: str, body: Any, label: str
) -> None:
    """Spec: Runtime identity is refused every profile and binding mutation —
    each attempt returns 403, is recorded as denied with the identity and the
    request's correlation id, and no profile or binding changes."""
    _setup_runtime_identity_registry()
    correlation = f"corr-rt-write-{label.replace(' ', '-')}"
    payload: dict[str, Any] | None = None
    if isinstance(body, str):
        if body == "create-profile":
            payload = {
                "name": "runtime-created-profile",
                "provider": "openai",
                "baseUrl": "https://api.openai.com/v1",
                "modelId": "gpt-4o",
                "authType": "apiKey",
                "secretReference": "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-new-a1b2c3",
                "timeoutSeconds": 60,
                "maxTokens": 4096,
            }
        elif body == "patch-profile":
            payload = {"maxTokens": 3000}
        elif body == "create-binding":
            payload = {"agent": "runtime-new-agent", "profileName": "fast"}
        elif body == "rebind-binding":
            payload = {"profileName": "fast"}
    headers: dict[str, Any] = {
        "Idempotency-Key": f"key-rt-{label.replace(' ', '-')}",
        "X-Correlation-Id": correlation,
    }
    with model_registry_wsgi.caller_injection():
        baseline = _model_registry_tables()
        envelopes_before = len(model_registry_wsgi.published_envelopes())
        result = model_registry_wsgi.call(
            method, path, headers=headers, json_body=payload
        )
        assert result.status == 403, f"{label}: {result.status} {result.body}"
        assert isinstance(result.body, dict)
        assert result.body.get("code") == "403"
        assert "sk-" not in json.dumps(result.body)

        assert _model_registry_tables() == baseline, "the registry rows are unchanged"
        assert len(model_registry_wsgi.published_envelopes()) == envelopes_before

        rows = _identity_audit_rows()
        matching = [
            row
            for row in rows
            if row.get("correlation_id") == correlation
            and row.get("actor") == RUNTIME_CLIENT_ID
            and row.get("outcome") == "denied"
        ]
        assert matching, f"a denied audit row is recorded for {label}"
        assert matching[0]["actor_kind"] == "client"
        assert matching[0]["action"] == "request.denied"
        assert matching[0]["target"].startswith(("ModelProfile", "AgentModelBinding"))


def test_model_registry__runtime_service_identity_read_only__user_callers_keep_their_existing_model_registry_access(
) -> None:
    """Spec: User callers keep their existing model-registry access — the
    administrator's update succeeds as before, the non-admin user's attempt is
    refused with a forbidden error and no change."""
    model_registry_wsgi.reset_harness()
    cedar = _install_model_registry_cedar()
    model_registry_wsgi.set_caller(model_registry_wsgi.ADMIN_CALLER)
    admin_correlation = "corr-user-admin-update"
    with model_registry_wsgi.caller_injection():
        admin_update = model_registry_wsgi.call(
            "PATCH",
            f"{MR_PROFILES}/{model_registry_wsgi.REASONING_ID}",
            headers={
                "Idempotency-Key": "key-admin-update",
                "X-Correlation-Id": admin_correlation,
            },
            json_body={"maxTokens": 3000},
        )
        assert admin_update.status == 200, admin_update.body
        assert admin_update.body["maxTokens"] == 3000

        model_registry_wsgi.set_caller(model_registry_wsgi.NONADMIN_CALLER)
        baseline = _model_registry_tables()
        nonadmin_correlation = "corr-user-nonadmin-update"
        nonadmin_update = model_registry_wsgi.call(
            "PATCH",
            f"{MR_PROFILES}/{model_registry_wsgi.REASONING_ID}",
            headers={
                "Idempotency-Key": "key-nonadmin-update",
                "X-Correlation-Id": nonadmin_correlation,
            },
            json_body={"maxTokens": 4000},
        )
        assert nonadmin_update.status == 403, nonadmin_update.body
        assert nonadmin_update.body.get("code") == "403"
        assert _model_registry_tables() == baseline
        denied_rows = [
            row
            for row in _identity_audit_rows()
            if row.get("correlation_id") == nonadmin_correlation
            and row.get("actor") == model_registry_wsgi.NONADMIN_CALLER.subject
            and row.get("outcome") == "denied"
        ]
        assert len(denied_rows) == 1

    # The admin's update was decided as an admin User; the non-admin was denied.
    assert any(
        call["principal"]["entityType"] == "User"
        and call["principal"]["entityId"] == model_registry_wsgi.ADMIN_CALLER.subject
        for call in cedar.calls
    )
    assert any(
        call["principal"]["entityId"] == model_registry_wsgi.NONADMIN_CALLER.subject
        for call in cedar.calls
    )


# ===========================================================================
# Model-registry resolution scenarios (real handler)
# ===========================================================================


def test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_returns_the_full_runtime_configuration(
) -> None:
    """Spec: Resolution returns the full runtime configuration — provider,
    base URL, model id, auth type, secret reference, timeout, max tokens and
    fallback name, with no credential value."""
    model_registry_wsgi.reset_harness()
    with model_registry_wsgi.caller_injection():
        result = model_registry_wsgi.call(
            "GET",
            f"{MR_RESOLUTION}/reasoning",
            headers={"X-Correlation-Id": "corr-mr-full"},
        )
    assert result.status == 200, result.body
    assert result.headers.get("x-correlation-id") == "corr-mr-full"
    body = result.body
    assert body["profileName"] == "reasoning"
    assert body["provider"] == "openai"
    assert body["baseUrl"] == "https://api.openai.com/v1"
    assert body["modelId"] == "gpt-4o"
    assert body["authType"] == "apiKey"
    assert body["secretReference"] == (
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-reasoning-a1b2c3"
    )
    assert body["timeoutSeconds"] == 60
    assert body["maxTokens"] == 4096
    assert body["fallbackProfileName"] == "fast"
    rendered = json.dumps(body)
    assert "sk-" not in rendered
    assert "SENTINEL" not in rendered


def test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_is_repeatable_and_side_effect_free(
) -> None:
    """Spec: Resolution is repeatable and side-effect free — the same caller
    resolves profile `reasoning` twice, both configurations are equivalent, and
    the profile record is unchanged."""
    model_registry_wsgi.reset_harness()
    with model_registry_wsgi.caller_injection():
        baseline = _model_registry_tables()
        envelopes_before = len(model_registry_wsgi.published_envelopes())
        first = model_registry_wsgi.call(
            "GET", f"{MR_RESOLUTION}/reasoning", headers={"X-Correlation-Id": "corr-mr-r1"}
        )
        second = model_registry_wsgi.call(
            "GET", f"{MR_RESOLUTION}/reasoning", headers={"X-Correlation-Id": "corr-mr-r2"}
        )
    assert first.status == 200
    assert second.status == 200

    def comparable(body: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in body.items() if key != "resolvedAt"}

    assert comparable(first.body) == comparable(second.body)
    assert first.body["resolvedAt"] and second.body["resolvedAt"]
    assert _model_registry_tables() == baseline
    assert len(model_registry_wsgi.published_envelopes()) == envelopes_before


def test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_failure_modes_are_distinguishable(
) -> None:
    """Spec: Resolution failure modes are distinguishable — profiles `gone`
    (missing), `off` (deactivated) and `dangling` (missing secret reference)
    each fail identifying the profile name and its specific failure mode; no
    model call is attempted."""
    model_registry_wsgi.reset_harness()
    with model_registry_wsgi.caller_injection():
        missing = model_registry_wsgi.call("GET", f"{MR_RESOLUTION}/gone")
        deactivated = model_registry_wsgi.call("GET", f"{MR_RESOLUTION}/off")
        dangling = model_registry_wsgi.call("GET", f"{MR_RESOLUTION}/dangling")
    assert missing.status == 404
    assert missing.body["reason"] == "ProfileNotFound"
    assert "gone" in missing.body["message"]
    assert deactivated.status == 409
    assert deactivated.body["reason"] == "ProfileDeactivated"
    assert "off" in deactivated.body["message"]
    assert dangling.status == 409
    assert dangling.body["reason"] == "SecretReferenceMissing"
    assert "dangling" in dangling.body["message"]
    assert (
        missing.body["reason"] != deactivated.body["reason"] != dangling.body["reason"]
    )
    assert model_registry_wsgi.probe_transport().calls == []
    assert "sk-" not in json.dumps([missing.body, deactivated.body, dangling.body])


def test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_serves_the_runtime_service_identity(
) -> None:
    """Spec: Resolution serves the agent runtime's service identity — the
    runtime M2M client resolves `fast`, receives the runtime configuration
    with the secret reference and no credential value, and the response echoes
    the request's correlation id."""
    model_registry_wsgi.reset_harness()
    cedar = _install_model_registry_cedar()
    model_registry_wsgi.set_caller(
        Caller(kind="client", subject=RUNTIME_CLIENT_ID, roles=())
    )
    with model_registry_wsgi.caller_injection():
        result = model_registry_wsgi.call(
            "GET",
            f"{MR_RESOLUTION}/fast",
            headers={"X-Correlation-Id": "corr-rt-identity-resolution"},
        )
    assert result.status == 200, result.body
    assert result.headers.get("x-correlation-id") == "corr-rt-identity-resolution"
    body = result.body
    assert body["profileName"] == "fast"
    assert body["secretReference"] == (
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-fast-d4e5f6"
    )
    rendered = json.dumps(body)
    assert "sk-" not in rendered
    assert "SENTINEL" not in rendered
    assert cedar.calls and cedar.calls[-1]["action"]["actionId"] == MR_ALLOWED_ACTION
    assert cedar.calls[-1]["principal"] == {
        "entityType": "Client",
        "entityId": RUNTIME_CLIENT_ID,
    }


def test_model_registry__profiles_resolve_to_runtime_model_configuration__unreachable_secret_store_fails_resolution_without_a_model_call(
) -> None:
    """Spec: Unreachable secret store fails resolution without a model call —
    resolution fails with a service-unavailable error whose body carries no
    profile fields, names no profile and contains no credential value; the
    profile record is unchanged and no model call is attempted."""

    class FailingSecrets:
        def describe_secret(self, *, SecretId: str) -> dict[str, Any]:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
                "DescribeSecret",
            )

        def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
                "GetSecretValue",
            )

    model_registry_wsgi.reset_harness()
    model_registry_deps.set_secrets(FailingSecrets())
    with model_registry_wsgi.caller_injection():
        baseline = _model_registry_tables()
        result = model_registry_wsgi.call(
            "GET",
            f"{MR_RESOLUTION}/fast",
            headers={"X-Correlation-Id": "corr-mr-store-down"},
        )
    assert result.status == 503, result.body
    body = result.body
    assert isinstance(body, dict)
    assert body.get("reason") == "SecretStoreUnavailable"
    rendered = json.dumps(body)
    for profile_field in (
        "provider",
        "baseUrl",
        "modelId",
        "secretReference",
        "timeoutSeconds",
        "maxTokens",
        "profileName",
    ):
        assert profile_field not in rendered
    assert "fast" not in rendered
    assert "sk-" not in rendered
    assert "SENTINEL" not in rendered
    assert _model_registry_tables() == baseline, "the profile record is unchanged"
    assert model_registry_wsgi.probe_transport().calls == []


# ===========================================================================
# Cloud-marked variant (deployed dev; skipped unless GALAXY_RUN_CLOUD_TESTS=1)
# ===========================================================================


@pytest.mark.cloud
def test_model_registry__runtime_identity_and_gateway_tools_list_cloud() -> None:
    """@pytest.mark.cloud: repeat the read-only boundary against deployed dev
    plus the deployed gateway `tools/list` and one catalog read through the
    gateway. Skipped unless GALAXY_RUN_CLOUD_TESTS=1 (and skipped with a clear
    reason when the dev outputs or cloud tokens are not configured)."""
    import urllib.error
    import urllib.request

    outputs_file = ROOT / "infra" / "cdk-outputs.dev.json"
    if not outputs_file.exists():
        pytest.skip(f"{outputs_file} not found — deploy the dev stacks first")
    outputs = json.loads(outputs_file.read_text(encoding="utf-8"))
    model_registry = outputs.get("Galaxy-dev-ModelRegistry") or {}
    agent_runtime = outputs.get("Galaxy-dev-AgentRuntime") or {}
    api_endpoint = model_registry.get("ApiEndpoint")
    gateway_url = agent_runtime.get("GatewayUrl")
    if not api_endpoint or not gateway_url:
        pytest.skip("dev ModelRegistry/AgentRuntime stack outputs are not deployed yet")
    runtime_token = os.environ.get("GALAXY_CLOUD_RUNTIME_TOKEN", "").strip()
    user_token = os.environ.get("GALAXY_CLOUD_USER_TOKEN", "").strip()
    if not runtime_token or not user_token:
        pytest.skip(
            "GALAXY_CLOUD_RUNTIME_TOKEN and GALAXY_CLOUD_USER_TOKEN are required "
            "for the deployed cloud verification"
        )

    def _http(method: str, url: str, headers: dict[str, str], body: Any | None) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return int(response.status), json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            exc.close()
            return int(exc.code), json.loads(raw) if raw else None

    # Deployed model-registry read-only boundary with the runtime M2M token.
    base = str(api_endpoint).rstrip("/") + "/tmf-api/modelRegistryManagement/v1"
    status, binding = _http(
        "GET",
        f"{base}/agentModelBinding?agent=sample-agent",
        {
            "Authorization": f"Bearer {runtime_token}",
            "X-Correlation-Id": "corr-cloud-rt-binding",
        },
        None,
    )
    assert status == 200, (status, binding)
    assert isinstance(binding, list)
    status, _denied = _http(
        "POST",
        f"{base}/modelProfile",
        {
            "Authorization": f"Bearer {runtime_token}",
            "Idempotency-Key": "key-cloud-rt-create",
            "X-Correlation-Id": "corr-cloud-rt-write",
        },
        {
            "name": "cloud-runtime-profile",
            "provider": "openai",
            "baseUrl": "https://api.openai.com/v1",
            "modelId": "gpt-4o",
            "authType": "apiKey",
            "secretReference": "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-cloud-a1b2c3",
            "timeoutSeconds": 60,
            "maxTokens": 2048,
        },
    )
    assert status == 403

    # Deployed gateway tools/list returns exactly the four allowlisted tools.
    mcp_headers = {
        "Authorization": f"Bearer {runtime_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    status, init = _http(
        "POST",
        gateway_url,
        mcp_headers,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "galaxy-cloud-test", "version": "0.1.0"},
            },
        },
    )
    assert status == 200, (status, init)
    status, listed = _http(
        "POST",
        gateway_url,
        mcp_headers,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert status == 200, (status, listed)
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {
        "listProductSpecification",
        "getProductSpecification",
        "updateProductSpecification",
        "list_my_notifications",
    }

    # One catalog read through the gateway with the acting user's token and a
    # correlation id; the component echoes the correlation id.
    correlation = "corr-cloud-catalog-read"
    status, read = _http(
        "POST",
        gateway_url,
        {
            **mcp_headers,
            "X-Galaxy-Caller-Token": user_token,
            "X-Correlation-Id": correlation,
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "listProductSpecification",
                "arguments": {"lifecycleStatus": "active", "limit": 5},
            },
        },
    )
    assert status == 200, (status, read)
    assert "result" in read, read
    assert correlation in json.dumps(read)
