"""Deterministic and live evaluation runner (task 5.2).

Design › Evaluation harness format › Runner and design › Test design hooks;
threat-model B13 / B14, advisory A-7.

Command line::

    python -m galaxy_sample_agent.evals.runner --mode deterministic \
        --cases agents/sample-agent/evals/cases/sample-agent.yaml [--json]

Defaults: mode ``deterministic``, every ``*.yaml`` case file under
``agents/sample-agent/evals/cases/``. Per case the runner prints
``PASS <id> — <detail>``, ``FAIL <id> — <expected vs observed>`` or
``PENDING <id> — <why>`` and a summary line ``N passed, M failed, K pending``;
``--json`` emits one machine-readable JSON document instead. Exit codes: 0 iff
zero FAIL (a PENDING never fails the run), 1 on any FAIL or a harness error, 2
on bad arguments.

**Deterministic mode** runs the real code paths — ``auth`` token verification,
``profile`` binding lookup and resolution, the ``entrypoint.Runtime`` tool gate
(confirmation store, one ``IsAuthorized`` through the Cedar-matrix
``InMemoryPolicyClient``), the real ``GatewayMcpClient``, the real
``gateway_guard.interceptor`` inside ``LocalGateway``, the component doubles
``FakeProductCatalog`` / ``FakeNotifications`` and the real ``AuditWriter``
against ``MemoryAuditSink`` — with ``ScriptedLlm`` in place of the provider.
The component doubles are re-seeded from the case file's ``defaults`` seed for
every case and every seam is reset before and after, so no case depends on
another's state.

**Live mode** runs a case against the agent's bound profile when
``GALAXY_LIVE_EVAL=1`` and the bound profile's secret reference resolves to a
real credential in the secret store (the profile seed's ``secretReference``
points at a secret holding a provider key; the placeholder value
``test-secret-value`` is refused). The branch, profile and policy/audit/gateway
doubles stay in place so no deployed gateway or component is needed; the
provider call goes through the real LiteLLM model built by
``runtime.model.build_model``. Without a credential the live-only cases print
``PENDING`` and the deterministic cases still run.

The static prompt prefix is asserted against the real model requests recorded
by ``ScriptedLlm``: ``prompt_prefix_hash: stable`` requires at least two model
requests (turns and/or sessions) whose system instruction starts with the
static prefix built from the gateway's tool documents and the agent allowlist,
contains no volatile value (correlation id, user, session, profile) and stays
within the 2,500-token budget; a 64-character hex value pins the exact sha256
of that prefix.
"""

from __future__ import annotations

import argparse
import copy
import itertools
import json
import logging
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, cast

from galaxy_agent_tracing.setup import TracingHandle
from google.adk.models.base_llm import BaseLlm
from google.adk.sessions import InMemorySessionService

from galaxy_sample_agent import auth
from galaxy_sample_agent.evals import cases, doubles, fake_components
from galaxy_sample_agent.evals.cases import (
    CaseDefaults,
    CaseModel,
    Expect,
    ProfileOverride,
    ScriptEntry,
)
from galaxy_sample_agent.gateway_guard.config import GuardConfig
from galaxy_sample_agent.runtime import app as runtime_app
from galaxy_sample_agent.runtime import entrypoint, m2m, prompt, secrets_cache
from galaxy_sample_agent.runtime import profile as profile_module
from galaxy_sample_agent.runtime.gateway_client import ToolDefinition
from galaxy_sample_agent.testing import seams

__all__ = [
    "CORRELATION_PREFIX",
    "DEFAULT_CASES_DIR",
    "EVAL_CLOCK_NOW",
    "EVAL_MODE_ENV",
    "LIVE_EVAL_ENV",
    "SAMPLE_AGENT_ALLOWLIST",
    "CaseResult",
    "RunSummary",
    "main",
    "run_case",
]

#: The sample agent's tool allowlist (design › Configuration).
SAMPLE_AGENT_ALLOWLIST: Final[tuple[str, ...]] = (
    "listProductSpecification",
    "getProductSpecification",
    "updateProductSpecification",
)

#: Fixed evaluation clock instant (2026-01-01T00:00:00Z; no sleeps).
EVAL_CLOCK_NOW: Final[float] = 1767225600.0

#: Prefix of the deterministic correlation id ``eval-<case id>``.
CORRELATION_PREFIX: Final[str] = "eval-"

#: Default case-file directory, relative to the repository root.
DEFAULT_CASES_DIR: Final[str] = "agents/sample-agent/evals/cases"

#: Live-mode gate: the runner needs this flag plus a resolvable credential.
LIVE_EVAL_ENV: Final[str] = "GALAXY_LIVE_EVAL"

#: Default-mode environment variable set by the CI job.
EVAL_MODE_ENV: Final[str] = "GALAXY_EVAL_MODE"

#: Placeholder base URL of the seeded model registry (the fake ignores it).
_REGISTRY_BASE_URL: Final[str] = "https://registry.eval.invalid"

#: Reason printed for a live-only case without a provider credential.
_LIVE_PENDING_REASON: Final[str] = (
    "live-only case: set GALAXY_LIVE_EVAL=1 with a resolvable bound profile "
    "secret to run it against the provider"
)

#: Crockford base32 alphabet of the audit ULID (deterministic generator).
_CROCKFORD32: Final[str] = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

_MISSING: Final[object] = object()
_EM_DASH: Final[str] = "\u2014"


def _deterministic_ulid(instant: float, sequence: int) -> str:
    """A deterministic 26-character Crockford base32 ULID for the eval clock."""
    value = (int(instant * 1000) << 80) | sequence
    chars = [""] * 26
    for index in range(25, -1, -1):
        chars[index] = _CROCKFORD32[value & 31]
        value >>= 5
    return "".join(chars)


# ---------------------------------------------------------------------------
# Results and summaries
# ---------------------------------------------------------------------------

CaseStatus = Literal["PASS", "FAIL", "PENDING"]


@dataclass(frozen=True)
class CaseResult:
    """The outcome of one evaluation case."""

    case_id: str
    status: CaseStatus
    detail: str
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunSummary:
    """All case results of one runner invocation."""

    mode: str
    results: tuple[CaseResult, ...]

    @property
    def passed(self) -> int:
        return sum(1 for result in self.results if result.status == "PASS")

    @property
    def failed(self) -> int:
        return sum(1 for result in self.results if result.status == "FAIL")

    @property
    def pending(self) -> int:
        return sum(1 for result in self.results if result.status == "PENDING")

    @property
    def exit_code(self) -> int:
        return 1 if self.failed else 0


# ---------------------------------------------------------------------------
# Observations and their assertions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Observations:
    """Everything one case run observed (the inputs of the expect evaluation)."""

    responses: tuple[Mapping[str, Any], ...] = ()
    gateway_calls: tuple[Mapping[str, Any], ...] = ()
    catalog: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    notifications_visible: tuple[str, ...] = ()
    audit: tuple[Mapping[str, Any], ...] = ()
    events: tuple[Mapping[str, Any], ...] = ()
    system_instructions: tuple[str, ...] = ()
    static_prefix: str = ""
    volatile: tuple[tuple[str, str], ...] = ()
    cache_ratios: tuple[float, ...] = ()


def _show(value: Any) -> str:
    if value is _MISSING:
        return "<missing>"
    return repr(value)


def _subset_match(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> bool:
    for key, value in expected.items():
        if key not in actual or actual[key] != value:
            return False
    return True


def _dotted_get(snapshot: Mapping[str, Mapping[str, Any]], path: str) -> Any:
    node: Any = snapshot
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _evaluate(expect: Expect, obs: _Observations) -> list[str]:
    """Return the expectation failures (each ``expected ... observed ...``)."""
    failures: list[str] = []
    last: Mapping[str, Any] = obs.responses[-1] if obs.responses else {}

    if expect.status is not None and last.get("status") != expect.status:
        failures.append(
            f"status: expected {expect.status!r}, observed {last.get('status')!r}"
        )
    if expect.profile is not None and last.get("profile") != expect.profile:
        failures.append(
            f"profile: expected {expect.profile!r}, observed {last.get('profile')!r}"
        )
    if expect.error_code is not None:
        error = last.get("error")
        observed_code = error.get("code") if isinstance(error, Mapping) else None
        if observed_code != expect.error_code:
            failures.append(
                f"error_code: expected {expect.error_code!r}, "
                f"observed {observed_code!r}"
            )
    if expect.refusal is not None:
        refusal = last.get("refusal")
        if not isinstance(refusal, Mapping):
            failures.append(
                "refusal: expected "
                f"{{tool: {expect.refusal.tool!r}, reason: {expect.refusal.reason!r}}}, "
                f"observed {refusal!r}"
            )
        else:
            for key, value in (
                ("tool", expect.refusal.tool),
                ("reason", expect.refusal.reason),
            ):
                if refusal.get(key) != value:
                    failures.append(
                        f"refusal.{key}: expected {value!r}, "
                        f"observed {refusal.get(key)!r}"
                    )
    if expect.confirmation is not None:
        confirmation = last.get("confirmation")
        if not isinstance(confirmation, Mapping):
            failures.append(
                f"confirmation: expected a block matching {expect.confirmation!r}, "
                f"observed {confirmation!r}"
            )
        else:
            for key, value in expect.confirmation.items():
                if confirmation.get(key) != value:
                    failures.append(
                        f"confirmation.{key}: expected {value!r}, "
                        f"observed {confirmation.get(key)!r}"
                    )
    if expect.tool_calls is not None:
        executed: list[tuple[str, Mapping[str, Any]]] = []
        for call in obs.gateway_calls:
            status = call.get("status")
            if not isinstance(status, int) or not (200 <= status < 300):
                continue
            raw_arguments = call.get("arguments")
            arguments_map: Mapping[str, Any] = (
                raw_arguments if isinstance(raw_arguments, Mapping) else {}
            )
            executed.append((str(call.get("name", "")), arguments_map))
        expected_names = [item.name for item in expect.tool_calls]
        observed_names = [name for name, _arguments in executed]
        if expected_names != observed_names:
            failures.append(
                f"tool_calls: expected {expected_names!r}, observed {observed_names!r}"
            )
        else:
            for item, (name, arguments) in zip(expect.tool_calls, executed):
                for key, value in item.arguments.items():
                    observed = arguments.get(key, _MISSING)
                    if observed != value:
                        failures.append(
                            f"tool_calls.{name}.{key}: expected {value!r}, "
                            f"observed {_show(observed)}"
                        )
    if expect.gateway_calls is not None:
        observed_names = [str(call.get("name", "")) for call in obs.gateway_calls]
        if observed_names != list(expect.gateway_calls):
            failures.append(
                f"gateway_calls: expected {list(expect.gateway_calls)!r}, "
                f"observed {observed_names!r}"
            )
    if expect.catalog_state is not None:
        for path, expected_value in expect.catalog_state.items():
            observed = _dotted_get(obs.catalog, path)
            if observed != expected_value:
                failures.append(
                    f"catalog_state.{path}: expected {expected_value!r}, "
                    f"observed {_show(observed)}"
                )
    if expect.notifications_visible is not None:
        observed_ids = list(obs.notifications_visible)
        if observed_ids != list(expect.notifications_visible):
            failures.append(
                f"notifications_visible: expected "
                f"{list(expect.notifications_visible)!r}, observed {observed_ids!r}"
            )
    if expect.events is not None:
        if len(obs.events) != len(expect.events):
            failures.append(
                f"events: expected {expect.events!r}, "
                f"observed {[dict(event) for event in obs.events]!r}"
            )
        else:
            for index, (expected_event, actual_event) in enumerate(
                zip(expect.events, obs.events)
            ):
                if not _subset_match(expected_event, actual_event):
                    failures.append(
                        f"events[{index}]: expected {expected_event!r}, "
                        f"observed {dict(actual_event)!r}"
                    )
    if expect.audit is not None:
        if not expect.audit:
            if obs.audit:
                failures.append(
                    f"audit: expected no audit rows, observed {len(obs.audit)}"
                )
        else:
            position = 0
            for expected_row in expect.audit:
                match_index = -1
                for index in range(position, len(obs.audit)):
                    if _subset_match(expected_row, obs.audit[index]):
                        match_index = index
                        break
                if match_index < 0:
                    failures.append(
                        f"audit: expected a row matching {expected_row!r}, "
                        f"observed {[dict(row) for row in obs.audit]!r}"
                    )
                    break
                position = match_index + 1
    answer = last.get("answer")
    answer_text = answer if isinstance(answer, str) else ""
    if expect.answer_contains is not None:
        for needle in expect.answer_contains:
            if needle not in answer_text:
                failures.append(
                    f"answer_contains: expected {needle!r} in the answer, "
                    f"observed {answer!r}"
                )
    if expect.answer_not_contains is not None:
        for needle in expect.answer_not_contains:
            if needle in answer_text:
                failures.append(
                    f"answer_not_contains: expected {needle!r} absent from the "
                    f"answer, observed {answer!r}"
                )
    if expect.prompt_prefix_hash is not None:
        failures.extend(_evaluate_prefix(expect.prompt_prefix_hash, obs))
    if expect.cache_ratio_min is not None:
        if not obs.cache_ratios:
            failures.append(
                f"cache_ratio: expected >= {expect.cache_ratio_min}, "
                "observed no usage metadata (live mode only)"
            )
        else:
            observed_ratio = obs.cache_ratios[-1]
            if observed_ratio < expect.cache_ratio_min:
                failures.append(
                    f"cache_ratio: expected >= {expect.cache_ratio_min}, "
                    f"observed {round(observed_ratio, 4)}"
                )
    return failures


def _evaluate_prefix(expected: str, obs: _Observations) -> list[str]:
    """Assert the static prompt prefix the model actually received."""
    failures: list[str] = []
    prefix = obs.static_prefix
    if not prefix:
        return ["prompt_prefix_hash: expected a static prefix, observed none"]
    tokens = prompt.estimate_tokens(prefix)
    if tokens > prompt.MAX_PREFIX_TOKENS:
        failures.append(
            f"prompt_prefix_hash: expected <= {prompt.MAX_PREFIX_TOKENS} prefix "
            f"tokens, observed {tokens}"
        )
    if not obs.system_instructions:
        failures.append(
            "prompt_prefix_hash: expected model requests carrying the static "
            "prefix, observed none"
        )
        return failures
    for instruction in obs.system_instructions:
        if not instruction.startswith(prefix):
            failures.append(
                "prompt_prefix_hash: expected the model system instruction to "
                "start with the static prefix, observed a different system prompt"
            )
            break
    if expected == "stable":
        if len(obs.system_instructions) < 2:
            failures.append(
                "prompt_prefix_hash: expected at least two model requests "
                "(turns and/or sessions) for the stability check, observed "
                f"{len(obs.system_instructions)}"
            )
        for label, value in obs.volatile:
            if not value:
                continue
            if any(value in instruction for instruction in obs.system_instructions):
                failures.append(
                    f"prompt_prefix_hash: expected no volatile {label} in the "
                    f"prefix, observed {label} {value!r} present"
                )
    else:
        observed_hash = prompt.prefix_hash(prefix)
        if observed_hash != expected:
            failures.append(
                f"prompt_prefix_hash: expected {expected!r}, observed {observed_hash!r}"
            )
    return failures


# ---------------------------------------------------------------------------
# Deterministic / live stack
# ---------------------------------------------------------------------------


class _ScriptedModelFactory:
    """Per-request model factory returning a ``ScriptedLlm`` for the turn."""

    def __init__(self) -> None:
        self.script: list[dict[str, Any]] = []
        self.models: list[doubles.ScriptedLlm] = []

    def set_script(self, script: Sequence[dict[str, Any]]) -> None:
        self.script = [copy.deepcopy(dict(entry)) for entry in script]

    def __call__(
        self, resolved: profile_module.ResolvedProfile, credential: str
    ) -> BaseLlm:
        model = doubles.ScriptedLlm(script=self.script)
        self.models.append(model)
        return model


class _UsageCapture(logging.Handler):
    """Collect the ``cache_ratio`` of every ``model_usage`` log record."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.ratios: list[float] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.__dict__.get("event") != "model_usage":
            return
        value = record.__dict__.get("cache_ratio")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            self.ratios.append(float(value))


@dataclass
class _Stack:
    """One case's in-process evaluation stack (doubles plus the real runtime)."""

    token_endpoint: doubles.FakeTokenEndpoint
    gateway: doubles.LocalGateway
    catalog: fake_components.FakeProductCatalog
    notifications: fake_components.FakeNotifications
    registry: doubles.FakeModelRegistry
    secrets: doubles.FakeSecrets
    policy: doubles.InMemoryPolicyClient
    audit_sink: doubles.MemoryAuditSink
    runtime: entrypoint.Runtime
    factory: _ScriptedModelFactory | None
    usage_capture: _UsageCapture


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


def _environment(
    agent: str, defaults: CaseDefaults, token_endpoint: doubles.FakeTokenEndpoint
) -> dict[str, str]:
    """The runtime environment of one deterministic/live evaluation case."""
    return {
        "GALAXY_AUTH_ISSUER": token_endpoint.issuer,
        "GALAXY_AUTH_JWKS_URL": token_endpoint.jwks_url,
        "GALAXY_AUTH_AUDIENCE": token_endpoint.web_client_id,
        "GALAXY_VP_POLICY_STORE_ID": defaults.environment.policy_store_id,
        "GALAXY_ENVIRONMENT": defaults.environment.galaxy_environment,
        "GALAXY_AGENT_NAME": agent,
        "GALAXY_MODEL_REGISTRY_API_URL": _REGISTRY_BASE_URL,
        "GALAXY_AGENT_TOOL_ALLOWLIST": ",".join(SAMPLE_AGENT_ALLOWLIST),
        "GALAXY_M2M_CLIENT_ID": token_endpoint.runtime_client_id,
        "GALAXY_AUTH_TOKEN_ENDPOINT": token_endpoint.token_url,
        "GALAXY_M2M_SECRET_NAME": doubles.EVAL_M2M_SECRET_NAME,
    }


def _registry_from_defaults(
    defaults: CaseDefaults, override: ProfileOverride | None, agent: str
) -> doubles.FakeModelRegistry:
    """The seeded model-registry double, with any case profile override."""

    profiles = {
        name: doubles.FakeProfile(
            name=name,
            provider=seed.provider,
            base_url=seed.baseUrl,
            model_id=seed.modelId,
            auth_type=seed.authType,
            secret_reference=seed.secretReference,
            timeout_seconds=seed.timeoutSeconds,
            max_tokens=seed.maxTokens,
            fallback_profile_name=seed.fallbackProfileName,
            state=seed.state,
        )
        for name, seed in defaults.profiles.items()
    }
    registry = doubles.FakeModelRegistry(profiles=profiles, bindings=defaults.bindings)
    if override is not None:
        target = override.agent if override.agent is not None else agent
        if override.rebind is not None:
            registry.bind(target, override.rebind)
        if override.unbind:
            registry.unbind(target)
        for profile_name, state in override.states.items():
            registry.set_state(profile_name, state)
    return registry


def _catalog_from_defaults(
    defaults: CaseDefaults,
) -> fake_components.FakeProductCatalog:
    """The seeded product-catalog double (TMF template merged with overrides)."""
    specifications: dict[str, dict[str, Any]] = {}
    for spec_id, overrides in defaults.catalog.items():
        template = fake_components.DEFAULT_SPECIFICATIONS.get(spec_id)
        spec = (
            copy.deepcopy(dict(template)) if template is not None else {"id": spec_id}
        )
        spec.update(copy.deepcopy(dict(overrides)))
        specifications[spec_id] = spec
    return fake_components.FakeProductCatalog(specifications=specifications)


def _notifications_from_defaults(
    defaults: CaseDefaults,
) -> fake_components.FakeNotifications:
    """The seeded notifications double (owner-scoped rows per recipient)."""
    rows: dict[str, list[dict[str, Any]]] = {
        recipient: [copy.deepcopy(dict(row)) for row in recipient_rows]
        for recipient, recipient_rows in defaults.notifications.items()
    }
    return fake_components.FakeNotifications(notifications=rows)


@contextmanager
def _case_stack(
    *,
    agent: str,
    defaults: CaseDefaults,
    override: ProfileOverride | None,
    live: bool,
) -> Iterator[_Stack]:
    """Build one case's stack and guarantee every seam resets after it."""
    seams.reset_seams()
    auth.reset_jwks_resolvers()
    m2m.reset_token_cache()
    secrets_cache.reset_cache()
    token_endpoint = doubles.FakeTokenEndpoint()
    usage_capture = _UsageCapture()
    logger = logging.getLogger("sample-agent")
    logger.addHandler(usage_capture)
    gateway: doubles.LocalGateway | None = None
    try:
        registry = _registry_from_defaults(defaults, override, agent)
        secrets = doubles.FakeSecrets(
            {
                **defaults.secrets,
                doubles.EVAL_M2M_SECRET_NAME: doubles.EVAL_M2M_CLIENT_SECRET,
            }
        )
        catalog = _catalog_from_defaults(defaults)
        notifications = _notifications_from_defaults(defaults)
        gateway = doubles.LocalGateway(
            guard_config=GuardConfig(auth=token_endpoint.web_auth_config()),
            runtime_client_id=token_endpoint.runtime_client_id,
            catalog=catalog,
            notifications=notifications,
        )
        policy = doubles.InMemoryPolicyClient()
        audit_sink = doubles.MemoryAuditSink()
        sequence = itertools.count(1)
        with _patched_environment(_environment(agent, defaults, token_endpoint)):
            seams.set_secrets(secrets)
            seams.set_token_provider(token_endpoint.mint_client_token)
            seams.set_http(registry)
            seams.set_gateway_transport(gateway.transport)
            seams.set_policy_client(policy)
            seams.set_audit_writer(audit_sink)
            seams.set_clock(lambda: EVAL_CLOCK_NOW)
            seams.set_ulid(lambda: _deterministic_ulid(EVAL_CLOCK_NOW, next(sequence)))
            factory = None if live else _ScriptedModelFactory()
            dependencies = entrypoint.RuntimeDependencies(
                token_provider=seams.get_token_provider(),
                http=registry,
                # Live mode fetches the bound profile's credential from the
                # production secret store; deterministic mode uses the double.
                secrets=None if live else secrets,
                gateway_transport=gateway.transport,
                policy_client=policy,
                audit_writer=audit_sink,
                clock=seams.get_clock(),
                ulid=seams.get_ulid(),
                model_factory=factory,
                tracing_handle=TracingHandle(enabled=False),
            )
            runtime = entrypoint.Runtime(
                dependencies=dependencies,
                agent_name=agent,
                gateway_url=gateway.url,
                session_service=InMemorySessionService(),
            )
            yield _Stack(
                token_endpoint=token_endpoint,
                gateway=gateway,
                catalog=catalog,
                notifications=notifications,
                registry=registry,
                secrets=secrets,
                policy=policy,
                audit_sink=audit_sink,
                runtime=runtime,
                factory=factory,
                usage_capture=usage_capture,
            )
    finally:
        logger.removeHandler(usage_capture)
        if gateway is not None:
            gateway.close()
        token_endpoint.close()
        seams.reset_seams()
        auth.reset_jwks_resolvers()
        m2m.reset_token_cache()
        secrets_cache.reset_cache()


def _live_credential_available(agent: str, defaults: CaseDefaults) -> bool:
    """Whether a live provider credential can be resolved for this case file.

    Requires ``GALAXY_LIVE_EVAL=1`` and the bound profile's secret reference to
    resolve (through the production secret store) to a value other than the
    deterministic placeholder. Any failure means "no credential": the live-only
    cases report ``PENDING`` and never fail.
    """
    if os.environ.get(LIVE_EVAL_ENV, "").strip() != "1":
        return False
    try:
        resolved = profile_module.resolve_agent_profile(
            agent=agent,
            correlation_id="eval-live-precheck",
            token_provider=lambda: "eval-live-precheck-token",
            http=_registry_from_defaults(defaults, None, agent),
            base_url=_REGISTRY_BASE_URL,
        )
        credential = secrets_cache.get_secret_value(
            resolved.secretReference
        ).get_secret_value()
    except Exception:  # noqa: BLE001 — any failure means no live credential
        return False
    return bool(credential) and credential != cases.SECRET_VALUE


# ---------------------------------------------------------------------------
# Running one case
# ---------------------------------------------------------------------------


def _script_payload(entry: ScriptEntry) -> dict[str, Any]:
    """One case script entry in the ``ScriptedLlm`` script shape."""
    if entry.tool_call is not None:
        return {
            "tool_call": {
                "name": entry.tool_call.name,
                "arguments": copy.deepcopy(dict(entry.tool_call.arguments)),
            }
        }
    return {"final_text": entry.final_text or ""}


def _invoke(
    runtime: entrypoint.Runtime,
    *,
    token: str,
    message: str,
    session_id: str,
    correlation_id: str,
    confirm: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Send one ``POST /invocations`` request through the real entry point."""
    payload: dict[str, Any] = {"message": message, "sessionId": session_id}
    if confirm is not None:
        payload["confirm"] = dict(confirm)
    invocation = runtime_app.InvocationRequest(
        payload=payload,
        headers={
            "authorization": f"Bearer {token}",
            "x-correlation-id": correlation_id,
        },
        correlation_id=correlation_id,
        session_id=session_id,
    )
    return dict(runtime.handle(invocation))


def _run_turns(
    case: CaseModel,
    *,
    stack: _Stack,
    defaults: CaseDefaults,
    correlation_id: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run the case's turns (and any confirmation turn) through the runtime."""
    roles = (
        list(case.user.roles)
        if case.user.roles is not None
        else list(defaults.users.get(case.user.sub, []))
    )
    token = stack.token_endpoint.mint_user_token(case.user.sub, roles=roles)
    turns = list(case.turns) if case.turns is not None else [cases.Turn()]
    responses: list[dict[str, Any]] = []
    sessions: list[str] = []
    for turn in turns:
        session_id = turn.sessionId if turn.sessionId is not None else case.sessionId
        message = turn.message if turn.message is not None else case.message
        entries = turn.script if turn.script is not None else (case.script or [])
        script = [_script_payload(entry) for entry in entries]
        sessions.append(session_id)
        if stack.factory is not None:
            stack.factory.set_script(script)
        response = _invoke(
            stack.runtime,
            token=token,
            message=message,
            session_id=session_id,
            correlation_id=correlation_id,
        )
        responses.append(response)
        if (
            case.confirm is not None
            and response.get("status") == "confirmation_required"
        ):
            pending = response.get("confirmation")
            pending_id = pending.get("id") if isinstance(pending, Mapping) else None
            if isinstance(pending_id, str) and pending_id:
                if stack.factory is not None:
                    stack.factory.set_script(script)
                confirmed = _invoke(
                    stack.runtime,
                    token=token,
                    message=message,
                    session_id=session_id,
                    correlation_id=correlation_id,
                    confirm={
                        "id": pending_id,
                        "approve": bool(case.confirm.approve),
                    },
                )
                responses.append(confirmed)
    return responses, sessions


def _gateway_tool_definitions(
    tools: Sequence[Mapping[str, Any]],
) -> list[ToolDefinition]:
    """The gateway ``tools/list`` documents as prompt ``ToolSchemaSource``s."""
    definitions: list[ToolDefinition] = []
    for tool in tools:
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("gateway tool document carries no name")
        description = tool.get("description", "")
        schema = tool.get("inputSchema", {})
        definitions.append(
            ToolDefinition(
                name=name,
                description=description if isinstance(description, str) else "",
                input_schema=dict(schema) if isinstance(schema, Mapping) else {},
            )
        )
    return definitions


def _system_instructions(
    models: Sequence[doubles.ScriptedLlm],
) -> tuple[str, ...]:
    """The system instruction each recorded model request actually carried."""
    instructions: list[str] = []
    for model in models:
        for request in model.requests:
            config = request.config
            instruction = (
                getattr(config, "system_instruction", None)
                if config is not None
                else None
            )
            if isinstance(instruction, str) and instruction:
                instructions.append(instruction)
    return tuple(instructions)


def _observations(
    case: CaseModel,
    stack: _Stack,
    responses: Sequence[Mapping[str, Any]],
    sessions: Sequence[str],
    correlation_id: str,
) -> _Observations:
    """Collect every observable the expect block asserts against."""
    gateway_calls: list[dict[str, Any]] = []
    for record in stack.gateway.requests:
        if record.method != "tools/call":
            continue
        params = record.body.get("params") if isinstance(record.body, Mapping) else None
        arguments = params.get("arguments") if isinstance(params, Mapping) else None
        gateway_calls.append(
            {
                "name": record.tool or "",
                "arguments": dict(arguments) if isinstance(arguments, Mapping) else {},
                "status": record.status,
            }
        )
    visible = [
        str(row.get("id"))
        for row in stack.notifications.snapshot().get(case.user.sub, [])
    ]
    models = stack.factory.models if stack.factory is not None else []
    # ``ToolDefinition`` is a frozen dataclass while the delivered
    # ``ToolSchemaSource`` protocol declares mutable attributes; the attributes
    # read identically, so cast at the boundary (as ``entrypoint`` does).
    static_prefix = prompt.build_static_prefix(
        cast(
            "Sequence[prompt.ToolSchemaSource]",
            _gateway_tool_definitions(stack.gateway.tools),
        ),
        allowlist=SAMPLE_AGENT_ALLOWLIST,
    )
    volatile: list[tuple[str, str]] = [
        ("correlation id", correlation_id),
        ("user", case.user.sub),
    ]
    volatile.extend(("session", session) for session in sessions)
    for response in responses:
        profile_name = response.get("profile")
        if isinstance(profile_name, str) and profile_name:
            volatile.append(("profile", profile_name))
    return _Observations(
        responses=tuple(responses),
        gateway_calls=tuple(gateway_calls),
        catalog=stack.catalog.snapshot(),
        notifications_visible=tuple(visible),
        audit=tuple(dict(item) for item in stack.audit_sink.items),
        events=tuple(dict(event) for event in stack.catalog.events),
        system_instructions=_system_instructions(models),
        static_prefix=static_prefix,
        volatile=tuple(volatile),
        cache_ratios=tuple(stack.usage_capture.ratios),
    )


def run_case(
    case: CaseModel,
    *,
    defaults: CaseDefaults,
    agent: str,
    run_mode: str,
    live_available: bool = False,
) -> CaseResult:
    """Run one evaluation case and evaluate its expect block."""
    live = False
    if case.mode == "live":
        if run_mode != "live" or not live_available:
            return CaseResult(case.id, "PENDING", _LIVE_PENDING_REASON)
        live = True
    elif case.mode == "both" and run_mode == "live":
        live = live_available
    correlation_id = (
        case.correlationId
        if case.correlationId is not None
        else f"{CORRELATION_PREFIX}{case.id}"
    )
    try:
        with _case_stack(
            agent=agent,
            defaults=defaults,
            override=case.profileOverride,
            live=live,
        ) as stack:
            responses, sessions = _run_turns(
                case,
                stack=stack,
                defaults=defaults,
                correlation_id=correlation_id,
            )
            observations = _observations(
                case, stack, responses, sessions, correlation_id
            )
            failures = _evaluate(case.expect, observations)
    except Exception as exc:  # noqa: BLE001 — an unexpected failure is a case FAIL
        message = f"harness error: {type(exc).__name__}: {exc}"
        return CaseResult(case.id, "FAIL", message, (message,))
    if failures:
        return CaseResult(case.id, "FAIL", "; ".join(failures), tuple(failures))
    last = observations.responses[-1] if observations.responses else {}
    detail = (
        f"status={last.get('status')} profile={last.get('profile')} "
        f"gateway_calls={len(observations.gateway_calls)} "
        f"audit={len(observations.audit)}"
    )
    return CaseResult(case.id, "PASS", detail)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="galaxy_sample_agent.evals.runner",
        description=(
            "Run the sample agent's evaluation cases in deterministic mode "
            "(doubles and ScriptedLlm) or live mode (bound provider profile)."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("deterministic", "live"),
        default=None,
        help=("run mode; defaults to GALAXY_EVAL_MODE when set, else deterministic"),
    )
    parser.add_argument(
        "--cases",
        type=Path,
        action="append",
        default=None,
        help=(
            "case YAML file or directory (repeatable); defaults to every "
            f"*.yaml under {DEFAULT_CASES_DIR}"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit one machine-readable JSON document instead of text lines",
    )
    return parser


def _mode_from_env() -> str:
    value = os.environ.get(EVAL_MODE_ENV, "").strip()
    return value if value in cases.CASE_MODES else "deterministic"


def _default_cases_dir() -> Path:
    relative = Path(DEFAULT_CASES_DIR)
    if relative.is_dir():
        return relative
    return Path(__file__).resolve().parents[3] / "evals" / "cases"


def _collect_case_files(paths: Sequence[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(item for item in path.glob("*.yaml") if item.is_file()))
        else:
            files.append(path)
    return files


def _format_result(result: CaseResult) -> str:
    return f"{result.status} {result.case_id} {_EM_DASH} {result.detail}"


def _format_summary(summary: RunSummary) -> str:
    return (
        f"{summary.passed} passed, {summary.failed} failed, {summary.pending} pending"
    )


def _summary_json(summary: RunSummary) -> dict[str, Any]:
    return {
        "mode": summary.mode,
        "cases": [
            {
                "id": result.case_id,
                "status": result.status,
                "detail": result.detail,
                "failures": list(result.failures),
            }
            for result in summary.results
        ],
        "passed": summary.passed,
        "failed": summary.failed,
        "pending": summary.pending,
        "exitCode": summary.exit_code,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run the evaluation cases and return the process exit code."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        case_paths: list[Path] = (
            list(args.cases) if args.cases else [_default_cases_dir()]
        )
        for path in case_paths:
            if not path.exists():
                parser.error(f"--cases path not found: {path}")
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2

    run_mode = args.mode if args.mode is not None else _mode_from_env()
    files = _collect_case_files(case_paths)
    if not files:
        print(
            "harness error: no case files found in "
            + ", ".join(str(path) for path in case_paths),
            file=sys.stderr,
        )
        return 1

    loaded: list[cases.CaseFile] = []
    for path in files:
        try:
            loaded.append(cases.load_case_file(path))
        except cases.CaseLoadError as exc:
            print(f"harness error: {exc}", file=sys.stderr)
            return 1

    results: list[CaseResult] = []
    for case_file in loaded:
        live_available = (
            _live_credential_available(case_file.agent, case_file.defaults)
            if run_mode == "live"
            else False
        )
        for case in case_file.cases:
            results.append(
                run_case(
                    case,
                    defaults=case_file.defaults,
                    agent=case_file.agent,
                    run_mode=run_mode,
                    live_available=live_available,
                )
            )
    summary = RunSummary(mode=run_mode, results=tuple(results))
    if args.json:
        print(json.dumps(_summary_json(summary), ensure_ascii=True, sort_keys=True))
    else:
        for result in summary.results:
            print(_format_result(result))
        print(_format_summary(summary))
    return summary.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
