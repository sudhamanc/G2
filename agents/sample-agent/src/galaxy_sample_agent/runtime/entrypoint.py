"""The per-request runtime entry for galaxy-sample-agent (task 4.2).

Design › Handlers › Runtime entry and › Handlers › Tool gate, design ›
Confirmation protocol, design › Error model, design › Prompt prefix and
caching (cache-usage surfacing). Threat-model T-1 / T-2 / T-10 / E-4 / E-6 /
R-6 / I-6, advisory A-7.

One request runs the fixed pipeline:

1. parse the request envelope (``extra="forbid"`` → 400), resolve the session
   id (body, else the AgentCore session header) and the correlation id
   (validated ``X-Correlation-Id``, else a fresh UUIDv4);
2. verify the bearer token and require a **User** principal (a Client-kind or
   invalid token is a 401 before any model or gateway call);
3. resolve the agent's binding and profile in the model registry for **every**
   request (no cache — a rebind or deactivation applies on the next request)
   with the runtime M2M token;
4. fetch the provider credential through ``secrets_cache`` (memory only);
5. build the LiteLLM model from the resolved profile and the ADK ``App``
   (static prefix from ``prompt.py``, tools from ``adk_bridge`` restricted to
   ``GALAXY_AGENT_TOOL_ALLOWLIST``, the pinned ``ContextCacheConfig``);
6. open the trace with ``run_agent`` / ``AgentRequestContext``
   (``model_profile`` = the resolved profile **name**) and surface the
   normalised cache usage on the trace metadata, a ``model_usage`` log record
   and the EMF metrics;
7. run the turn through the tool gate (allowlist/exposure → read-only direct
   call → acting user is a verified User → live matching accepted confirmation
   → one ``IsAuthorized`` → gateway call → audit);
8. apply the one-hop provider fallback on a provider-side failure only;
9. compose the response envelope; a ``confirmation_required`` outcome always
   wins over the model's wording.

``accept_confirmation`` is the only code path that moves a pending proposal to
an accepted confirmation, and it runs only after the user token is verified.

The session key is ``f"{runtimeSessionId}:{sub}"`` for the ADK session and for
the confirmation store, so two users sharing a session id string never share
conversation state or confirmations.

All collaborators are injected through :class:`RuntimeDependencies` (the
composition point reads the test seam package and passes them in); no
production module imports the test seam package (advisory A-7).
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import time
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, NoReturn, cast

from aws_lambda_powertools import Logger, Metrics
from galaxy_agent_tracing import (
    AgentRequestContext,
    TracingHandle,
    run_agent,
    setup_tracing,
)
from galaxy_agent_tracing.usage import CacheUsage, cache_usage_from_litellm
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import ValidationError

from galaxy_sample_agent.auth import (
    AuthConfig,
    AuthenticationError,
    Caller,
    extract_bearer_token,
    verify_user_access_token,
)
from galaxy_sample_agent.runtime import (
    adk_bridge,
    audit,
    confirmation,
    errors,
    gateway_client,
    m2m,
    model,
    permission,
    profile,
    prompt,
    secrets_cache,
)
from galaxy_sample_agent.runtime.app import InvocationRequest
from galaxy_sample_agent.runtime.gateway_client import (
    GatewayMcpClient,
    ToolError,
    ToolResult,
)
from galaxy_sample_agent.runtime.tool_descriptors import (
    ToolDescriptor,
    get_tool_descriptor,
)

__all__ = [
    "DEFAULT_AGENT_NAME",
    "OPERATION",
    "Runtime",
    "RuntimeDependencies",
    "ToolGate",
    "accept_confirmation",
    "handle_request",
    "reset_default_runtime",
]

_logger = Logger(service="sample-agent")
_metrics = Metrics(namespace="Galaxy", service="sample-agent")

#: Operation name of a chat turn on the trace (``sample-agent:chat``).
OPERATION: Final[str] = "chat"

#: Agent name when ``GALAXY_AGENT_NAME`` is unset.
DEFAULT_AGENT_NAME: Final[str] = "sample-agent"

#: Refusal reasons from the platform's exact vocabulary (design › Error model).
REFUSAL_CONFIRMATION_MISSING: Final[str] = "confirmation_missing"
REFUSAL_COMPONENT_ERROR: Final[str] = "component_error"

#: Contained configuration-error codes for runtime infrastructure failures.
AUTH_CONFIGURATION_INVALID_CODE: Final[str] = "AuthConfigurationInvalid"
GATEWAY_UNAUTHORIZED_CODE: Final[str] = "GatewayUnauthorized"
GATEWAY_UNAVAILABLE_CODE: Final[str] = "GatewayUnavailable"
INTERNAL_ERROR_CODE: Final[str] = "InternalError"

#: One same-key replay only on transport timeout / connection failure
#: (threat-model note: never on 409/400/deny, never on a read tool).
_REPLAYABLE_CATEGORIES: Final[frozenset[str]] = frozenset({"timeout", "unavailable"})

#: Secrets Manager seam: ``(secret_reference) -> SecretString``.
SecretsProvider = Callable[[str], str]
#: Runtime M2M token seam: ``() -> bearer token``.
TokenProvider = Callable[[], str]
#: Clock seam: ``() -> epoch seconds``.
Clock = Callable[[], float]
#: ULID seam: ``() -> 26-character Crockford base32 ULID``.
UlidGenerator = Callable[[], str]
#: Model seam: ``(resolved_profile, credential_value) -> ADK model``.
ModelFactory = Callable[[profile.ResolvedProfile, str], BaseLlm]


@dataclass(frozen=True)
class RuntimeDependencies:
    """Injected collaborators of one :class:`Runtime` (seams in tests).

    ``None`` selects the production collaborator of that seam; the composition
    point reads the test seams and passes their values here.
    """

    token_provider: TokenProvider | None = None
    http: profile.HttpTransport | None = None
    secrets: SecretsProvider | None = None
    gateway_transport: gateway_client.GatewayTransport | None = None
    policy_client: permission.PolicyClient | None = None
    audit_writer: audit.AuditSink | None = None
    clock: Clock | None = None
    ulid: UlidGenerator | None = None
    model_factory: ModelFactory | None = None
    tracing_handle: TracingHandle | None = None


def _rfc3339_millis(instant: float) -> str:
    """Format epoch seconds as RFC 3339 UTC with milliseconds."""
    return (
        datetime.fromtimestamp(instant, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _app_module() -> Any:
    """The running ``runtime.app`` module, preserving exception identity.

    ``python -m galaxy_sample_agent.runtime.app`` executes the app module as
    ``__main__``; importing ``galaxy_sample_agent.runtime.app`` afterwards
    would create a second module object whose ``InvalidRequestError`` /
    ``UnauthorizedError`` classes the running app does not catch. Resolve the
    exception classes from the running ``__main__`` module when it is the app,
    else from the imported app module.
    """
    running = sys.modules.get("__main__")
    if (
        running is not None
        and hasattr(running, "InvalidRequestError")
        and hasattr(running, "UnauthorizedError")
    ):
        return running
    return importlib.import_module("galaxy_sample_agent.runtime.app")


def _raise_invalid_request(
    message: str | None = None, *, code: str = "InvalidRequest"
) -> NoReturn:
    raise _app_module().InvalidRequestError(message, code=code)


def _raise_unauthorized() -> NoReturn:
    raise _app_module().UnauthorizedError()


def _parse_envelope(payload: Mapping[str, Any]) -> errors.RequestEnvelope:
    """Validate the request envelope (``extra="forbid"`` → 400)."""
    try:
        return errors.RequestEnvelope.model_validate(dict(payload))
    except ValidationError:
        _raise_invalid_request("request envelope is invalid")


def _resolve_session_ids(
    envelope: errors.RequestEnvelope, invocation: InvocationRequest
) -> tuple[str, str]:
    """Resolve the envelope ``sessionId`` and the execution ``runtimeSessionId``.

    The envelope echoes the request's session id (body ``sessionId``, else the
    AgentCore session header). The AgentCore ``runtimeSessionId`` header, when
    present, is the execution session id that forms the ``:sub``-scoped session
    key; when the header is absent the body ``sessionId`` is required and is
    used as the execution session id (design › Runtime HTTP contract).
    """
    header_session = invocation.session_id
    if isinstance(header_session, str) and header_session.strip():
        execution_session_id = header_session
    else:
        execution_session_id = ""
    body_session = envelope.sessionId
    if not execution_session_id and body_session is None:
        _raise_invalid_request(
            "sessionId is required when the runtime session header is absent"
        )
    if not execution_session_id:
        execution_session_id = body_session or ""
    envelope_session_id = (
        body_session if body_session is not None else execution_session_id
    )
    return envelope_session_id, execution_session_id


def _configuration_error_body(code: str, message: str) -> dict[str, Any]:
    """The HTTP 500 ``configuration_error`` body (design › Error model).

    ``message`` comes from the module that owns the code and names only the
    agent/profile and, for secret failures, the secret reference identifier.
    """
    return {
        "status": "configuration_error",
        "error": {"code": code, "message": message},
    }


def _gateway_configuration_error(exc: ToolError, *, agent_name: str) -> dict[str, Any]:
    """Map one gateway discovery failure to a contained configuration error.

    A gateway credential refusal is ``GatewayUnauthorized``; every other
    discovery failure (outage, timeout, malformed response) is
    ``GatewayUnavailable``. The message names only the agent — never a URL,
    status, token or gateway message.
    """
    if exc.category == "unauthenticated":
        return _configuration_error_body(
            GATEWAY_UNAUTHORIZED_CODE,
            f"agent {agent_name}: the runtime is not authorized to call the "
            "tool gateway",
        )
    return _configuration_error_body(
        GATEWAY_UNAVAILABLE_CODE,
        f"agent {agent_name}: the tool gateway could not list its tools",
    )


def _refusal_block(tool: str, reason: str) -> errors.RefusalBlock:
    return errors.RefusalBlock(tool=tool, reason=cast("errors.RefusalReason", reason))


def _final_response_text(event: Event) -> str | None:
    """The text of a final-response event, or ``None``."""
    if not event.is_final_response():
        return None
    content = event.content
    if content is None:
        return None
    texts: list[str] = []
    for part in content.parts or []:
        text = part.text
        if text:
            texts.append(text)
    if not texts:
        return None
    return texts[-1]


def _cache_usage(response: LlmResponse) -> CacheUsage | None:
    """Normalise one ADK ``LlmResponse``'s usage into :class:`CacheUsage`."""
    usage = response.usage_metadata
    if usage is None:
        return None
    cache_creation = getattr(usage, "cache_creation_input_tokens", 0)
    mapping: Mapping[str, Any] = {
        "prompt_tokens": usage.prompt_token_count or 0,
        "cache_read_input_tokens": usage.cached_content_token_count or 0,
        "cache_creation_input_tokens": cache_creation or 0,
    }
    return cache_usage_from_litellm(mapping)


def _update_trace_usage(handle: TracingHandle, usage: CacheUsage) -> None:
    """Attach the normalised cache usage to the active trace span (fail-open)."""
    if not handle.enabled or handle.client is None:
        return
    try:
        handle.client.update_current_span(
            metadata={
                "cache_read_input_tokens": str(usage.cache_read_input_tokens),
                "cache_ratio": f"{usage.cache_ratio:.2f}",
            }
        )
    except Exception:  # noqa: BLE001 — tracing fails open, never the request
        return


def _publish_metrics(
    *,
    dimensions: Mapping[str, str],
    metrics: Sequence[tuple[str, str, float]],
) -> None:
    """Publish one EMF metric set and clear the provider state after it.

    Powertools writes EMF only on a flush (the runtime is a container, not a
    decorated Lambda handler). ``flush_metrics`` emits the set and clears the
    provider's metric and dimension state, so nothing leaks into the next
    emission in a warm container; metric emission is best-effort and never
    fails the request. The metrics object is a seam: the production Powertools
    provider implements the flush/clear contract, while an injected recording
    double that only records calls is tolerated.
    """
    flush_metrics = getattr(_metrics, "flush_metrics", None)
    clear_metrics = getattr(_metrics, "clear_metrics", None)
    try:
        for name, dimension_value in dimensions.items():
            _metrics.add_dimension(name, dimension_value)
        for metric_name, unit, metric_value in metrics:
            _metrics.add_metric(metric_name, unit, metric_value)
        if callable(flush_metrics):
            flush_metrics()
    except Exception as exc:  # noqa: BLE001 — metrics never fail the request
        _logger.warning(
            "metric_emission_failed",
            extra={"metric_namespace": "Galaxy", "error_type": type(exc).__name__},
        )
    finally:
        if callable(clear_metrics):
            clear_metrics()


class _UsageRecordingLlm(BaseLlm):
    """``BaseLlm`` wrapper that normalises each response's cache usage."""

    model: str = "usage-recording"
    inner: BaseLlm
    last_usage: CacheUsage | None = None

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        async for response in self.inner.generate_content_async(
            llm_request, stream=stream
        ):
            usage = _cache_usage(response)
            if usage is not None:
                self.last_usage = usage
            yield response


class ToolGate:
    """The runtime tool gate, in the fixed order of design › Handlers › Tool gate.

    1. allowlist and gateway exposure → ``unknown_tool`` tool error, no gateway
       call, no audit row;
    2. read-only → the gateway call directly; a guard ``no_acting_user``
       refusal is audited for any tool class;
    3. side-effecting → verified User, live matching accepted confirmation
       (else propose + audit ``confirmation_missing``), one ``IsAuthorized``
       (fail closed), the gateway call with the derived
       ``X-Galaxy-Idempotency-Key`` (one same-key replay on a transport
       timeout/connection error only) and the ``executed``/``component_error``
       audit row.
    """

    def __init__(
        self,
        *,
        agent_name: str,
        caller: Caller,
        correlation_id: str,
        caller_token: str,
        session_id: str,
        allowlist: Sequence[str],
        exposed_tools: frozenset[str],
        gateway: GatewayMcpClient,
        confirmation_store: confirmation.ConfirmationStore,
        policy_client: permission.PolicyClient | None,
        audit_writer: audit.AuditSink,
        clock: Clock,
        ulid_generator: UlidGenerator,
    ) -> None:
        self._agent_name = agent_name
        self._caller = caller
        self._correlation_id = correlation_id
        self._caller_token = caller_token
        self._session_id = session_id
        self._allowlist = frozenset(allowlist)
        self._exposed_tools = exposed_tools
        self._gateway = gateway
        self._store = confirmation_store
        self._policy_client = policy_client
        self._audit_writer = audit_writer
        self._clock = clock
        self._ulid = ulid_generator
        self._confirmation: confirmation.PendingConfirmation | None = None
        self._refusal: errors.RefusalBlock | None = None

    @property
    def confirmation(self) -> confirmation.PendingConfirmation | None:
        """The pending proposal this turn stored, if any."""
        return self._confirmation

    @property
    def refusal(self) -> errors.RefusalBlock | None:
        """The refusal this turn recorded, if any."""
        return self._refusal

    async def __call__(self, tool: str, arguments: Mapping[str, Any]) -> str:
        """The ADK tool executor: run one model-requested tool call."""
        descriptor = get_tool_descriptor(tool)
        if (
            descriptor is None
            or tool not in self._allowlist
            or tool not in self._exposed_tools
        ):
            component = descriptor.component if descriptor is not None else "gateway"
            raise ToolError(component=component, category="unknown_tool", tool=tool)
        call_arguments = dict(arguments)
        if not descriptor.side_effecting:
            return self._call_read_tool(descriptor, call_arguments)
        return self._call_side_effecting_tool(descriptor, call_arguments)

    # -- read-only ---------------------------------------------------------

    def _call_read_tool(
        self, descriptor: ToolDescriptor, arguments: dict[str, Any]
    ) -> str:
        try:
            result = self._gateway.call_tool(
                descriptor.name,
                arguments,
                caller_token=self._caller_token,
                correlation_id=self._correlation_id,
                component=descriptor.component,
            )
        except ToolError as exc:
            if exc.category == permission.REFUSAL_NO_ACTING_USER:
                self._audit_no_acting_user(descriptor, args_hash=None)
                self._refusal = _refusal_block(
                    descriptor.name, permission.REFUSAL_NO_ACTING_USER
                )
            raise
        return result.text

    # -- side-effecting ----------------------------------------------------

    def _call_side_effecting_tool(
        self, descriptor: ToolDescriptor, arguments: dict[str, Any]
    ) -> str:
        if self._caller.kind != "user" or not self._caller.subject.strip():
            self._audit_no_acting_user(descriptor, args_hash=None)
            self._refusal = _refusal_block(
                descriptor.name, permission.REFUSAL_NO_ACTING_USER
            )
            raise ToolError(
                component=descriptor.component,
                category="no_acting_user",
                tool=descriptor.name,
            )

        try:
            arguments_hash = confirmation.args_hash(arguments)
        except confirmation.InvalidArguments:
            raise ToolError(
                component=descriptor.component,
                category="validation_error",
                reason="invalid_arguments",
                tool=descriptor.name,
            ) from None

        accepted = self._store.accepted_for(
            self._session_id,
            self._caller.subject,
            tool=descriptor.name,
            args_hash=arguments_hash,
        )
        if accepted is None:
            pending = self._store.propose(
                session_id=self._session_id,
                sub=self._caller.subject,
                tool=descriptor.name,
                arguments=arguments,
                correlation_id=self._correlation_id,
            )
            audit_result = self._record_refusal(
                descriptor,
                reason=REFUSAL_CONFIRMATION_MISSING,
                args_hash=arguments_hash,
                confirmation_id=pending.id,
            )
            self._confirmation = pending
            text = (
                f"confirmation required: the user must confirm {descriptor.name} "
                "with these exact arguments before it can run; do not retry"
            )
            if not audit_result.audit_written:
                text = f"{text} (audit_write_failed)"
            return text

        decision = permission.PermissionGate(self._policy_client).check(
            caller=self._caller, tool_name=descriptor.name, arguments=arguments
        )
        if not decision.allowed:
            reason = (
                decision.refusal_reason or permission.REFUSAL_PERMISSION_UNAVAILABLE
            )
            audit_result = self._record_refusal(
                descriptor,
                reason=reason,
                args_hash=arguments_hash,
                confirmation_id=None,
            )
            self._refusal = _refusal_block(descriptor.name, reason)
            text = f"refused: {descriptor.name} ({reason}); do not retry"
            if not audit_result.audit_written:
                text = f"{text} (audit_write_failed)"
            return text

        consumed = self._store.consume(accepted)
        key = confirmation.idempotency_key(
            self._caller.subject, descriptor.name, arguments_hash, consumed.id
        )

        result: ToolResult | None = None
        error: ToolError | None = None
        for attempt in (0, 1):
            try:
                result = self._gateway.call_tool(
                    descriptor.name,
                    arguments,
                    caller_token=self._caller_token,
                    correlation_id=self._correlation_id,
                    idempotency_key=key,
                    component=descriptor.component,
                )
            except ToolError as exc:
                error = exc
                if attempt == 0 and exc.category in _REPLAYABLE_CATEGORIES:
                    continue
                break
            else:
                break

        if result is not None:
            audit.record_executed(
                self._audit_writer,
                audit.AuditRecord(
                    correlation_id=self._correlation_id,
                    agent=self._agent_name,
                    tool=descriptor.name,
                    component=descriptor.component,
                    outcome=audit.OUTCOME_EXECUTED,
                    acting_user=self._caller.subject,
                    confirmation_id=consumed.id,
                    args_hash=arguments_hash,
                    confirmed_at=_rfc3339_millis(consumed.createdAt),
                    idempotency_key=key,
                ),
                now=self._clock(),
                ulid=self._ulid(),
            )
            return result.text

        assert error is not None
        if error.category == permission.REFUSAL_NO_ACTING_USER:
            self._audit_no_acting_user(descriptor, args_hash=arguments_hash)
            self._refusal = _refusal_block(
                descriptor.name, permission.REFUSAL_NO_ACTING_USER
            )
            raise error
        self._record_refusal(
            descriptor,
            reason=REFUSAL_COMPONENT_ERROR,
            args_hash=arguments_hash,
            confirmation_id=None,
        )
        self._refusal = _refusal_block(descriptor.name, REFUSAL_COMPONENT_ERROR)
        raise error

    # -- audit -------------------------------------------------------------

    def _record_refusal(
        self,
        descriptor: ToolDescriptor,
        *,
        reason: str,
        args_hash: str | None,
        confirmation_id: str | None,
    ) -> audit.RefusalAuditResult:
        return audit.record_refusal(
            self._audit_writer,
            audit.AuditRecord(
                correlation_id=self._correlation_id,
                agent=self._agent_name,
                tool=descriptor.name,
                component=descriptor.component,
                outcome=audit.OUTCOME_REFUSED,
                acting_user=self._caller.subject,
                reason=reason,
                confirmation_id=confirmation_id,
                args_hash=args_hash,
            ),
            now=self._clock(),
            ulid=self._ulid(),
        )

    def _audit_no_acting_user(
        self, descriptor: ToolDescriptor, *, args_hash: str | None
    ) -> None:
        audit.record_refusal(
            self._audit_writer,
            audit.AuditRecord(
                correlation_id=self._correlation_id,
                agent=self._agent_name,
                tool=descriptor.name,
                component=descriptor.component,
                outcome=audit.OUTCOME_REFUSED,
                acting_user=None,
                reason=permission.REFUSAL_NO_ACTING_USER,
                args_hash=args_hash,
            ),
            now=self._clock(),
            ulid=self._ulid(),
        )


class Runtime:
    """One warm agent runtime instance: process-local store, ADK sessions,
    the cached gateway ``tools/list`` client and the injected collaborators."""

    def __init__(
        self,
        *,
        dependencies: RuntimeDependencies | None = None,
        agent_name: str | None = None,
        allowlist: Sequence[str] | None = None,
        gateway_url: str | None = None,
        confirmation_store: confirmation.ConfirmationStore | None = None,
        session_service: Any | None = None,
        gateway: GatewayMcpClient | None = None,
    ) -> None:
        self._deps = dependencies if dependencies is not None else RuntimeDependencies()
        configured = (agent_name or os.environ.get("GALAXY_AGENT_NAME", "")).strip()
        self._agent_name = configured if configured else DEFAULT_AGENT_NAME
        self._allowlist = (
            tuple(allowlist)
            if allowlist is not None
            else adk_bridge.allowlist_from_env()
        )
        # The static auth configuration is resolved once (startup) and never
        # re-read per request; an incomplete configuration is a contained 500.
        self._auth_config: AuthConfig | None = self._load_auth_config()
        self._clock: Clock = (
            self._deps.clock if self._deps.clock is not None else time.time
        )
        ulid_seam = self._deps.ulid
        if ulid_seam is not None:
            self._ulid: UlidGenerator = ulid_seam
        else:
            self._ulid = lambda: audit.generate_ulid(self._clock())
        self._confirmation_store = (
            confirmation_store
            if confirmation_store is not None
            else confirmation.ConfirmationStore(clock=self._clock)
        )
        self._session_service: Any = (
            session_service if session_service is not None else InMemorySessionService()
        )
        self._tracing_handle = (
            self._deps.tracing_handle
            if self._deps.tracing_handle is not None
            else _default_tracing_handle()
        )
        self._audit_writer: audit.AuditSink = (
            self._deps.audit_writer
            if self._deps.audit_writer is not None
            else audit.AuditWriter()
        )
        token_provider = (
            self._deps.token_provider
            if self._deps.token_provider is not None
            else m2m.m2m_token_provider()
        )
        self._token_provider = token_provider
        self._gateway = (
            gateway
            if gateway is not None
            else GatewayMcpClient(
                gateway_url=gateway_url,
                token_provider=token_provider,
                transport=self._deps.gateway_transport,
            )
        )

    @property
    def confirmation_store(self) -> confirmation.ConfirmationStore:
        """The process-local confirmation store of this runtime."""
        return self._confirmation_store

    @staticmethod
    def _load_auth_config() -> AuthConfig | None:
        """Resolve the static auth configuration; ``None`` when incomplete."""
        try:
            return AuthConfig.from_env()
        except ValueError:
            return None

    def _authentication_config(self) -> AuthConfig | None:
        """The auth configuration resolved once per runtime, never per request."""
        if self._auth_config is None:
            self._auth_config = self._load_auth_config()
        return self._auth_config

    def tool_gate(
        self,
        *,
        caller: Caller,
        correlation_id: str,
        caller_token: str,
        session_id: str,
        allowlist: Sequence[str] | None = None,
        exposed_tools: frozenset[str] | None = None,
    ) -> ToolGate:
        """Build the tool gate for one request (also the unit-test entry)."""
        resolved_allowlist = (
            tuple(allowlist) if allowlist is not None else self._allowlist
        )
        resolved_exposed = (
            exposed_tools
            if exposed_tools is not None
            else frozenset(resolved_allowlist)
        )
        return ToolGate(
            agent_name=self._agent_name,
            caller=caller,
            correlation_id=correlation_id,
            caller_token=caller_token,
            session_id=session_id,
            allowlist=resolved_allowlist,
            exposed_tools=resolved_exposed,
            gateway=self._gateway,
            confirmation_store=self._confirmation_store,
            policy_client=self._deps.policy_client,
            audit_writer=self._audit_writer,
            clock=self._clock,
            ulid_generator=self._ulid,
        )

    # -- the request pipeline ----------------------------------------------

    def handle(self, invocation: InvocationRequest) -> dict[str, Any]:
        """Run one ``POST /invocations`` request through the fixed pipeline.

        Known configuration and gateway failures return a contained
        ``configuration_error`` body; the 400/401 handler exceptions
        (``InvalidRequestError`` / ``UnauthorizedError``) propagate to
        ``runtime.app`` for the HTTP status mapping; any other escape is
        contained as ``InternalError`` naming only the agent (F2).
        """
        try:
            return self._handle(invocation)
        except Exception as exc:  # contain every unexpected escape
            app_module = _app_module()
            if isinstance(
                exc, (app_module.InvalidRequestError, app_module.UnauthorizedError)
            ):
                raise
            correlation_id = errors.resolve_correlation_id(invocation.correlation_id)
            _logger.error(
                "unhandled_runtime_error",
                extra={
                    "correlation_id": correlation_id,
                    "agent": self._agent_name,
                    "error_type": type(exc).__name__,
                },
            )
            return _configuration_error_body(
                INTERNAL_ERROR_CODE,
                f"agent {self._agent_name}: the request could not be processed",
            )

    def _handle(self, invocation: InvocationRequest) -> dict[str, Any]:
        """The fixed pipeline behind :meth:`handle`."""
        # 1. envelope, session ids and correlation id
        envelope = _parse_envelope(invocation.payload)
        session_id, runtime_session_id = _resolve_session_ids(envelope, invocation)
        correlation_id = errors.resolve_correlation_id(invocation.correlation_id)

        # 2. verified User principal before any model or gateway call; the
        # auth configuration was resolved at startup and is not re-read here.
        config = self._authentication_config()
        if config is None:
            return _configuration_error_body(
                AUTH_CONFIGURATION_INVALID_CODE,
                f"agent {self._agent_name}: the runtime authentication "
                "configuration is invalid",
            )
        headers = {key.lower(): value for key, value in invocation.headers.items()}
        caller, caller_token = self._verify_caller(headers, config)
        session_key = f"{runtime_session_id}:{caller.subject}"

        # Confirmation turns run only after the token is verified.
        if envelope.confirm is not None:
            confirmation_request = confirmation.ConfirmationRequest(
                sessionId=session_key,
                sub=caller.subject,
                correlationId=correlation_id,
                confirm=confirmation.ConfirmChoice(
                    id=envelope.confirm.id, approve=envelope.confirm.approve
                ),
            )
            try:
                accept_confirmation(
                    confirmation_request, store=self._confirmation_store
                )
            except confirmation.ConfirmationMismatch:
                _raise_invalid_request(code="ConfirmationMismatch")
        self._confirmation_store.sweep()

        # 3. binding lookup + profile resolution for every request (no cache)
        try:
            resolved = profile.resolve_agent_profile(
                agent=self._agent_name,
                correlation_id=correlation_id,
                token_provider=self._deps.token_provider,
                http=self._deps.http,
            )
        except profile.ConfigurationError as exc:
            return _configuration_error_body(exc.code, exc.message)

        # 4. credential fetch (memory only) and 5. model construction
        try:
            credential = self._fetch_credential(resolved.secretReference)
            primary_model = self._build_model(resolved, credential)
        except (profile.ConfigurationError, secrets_cache.SecretFetchError) as exc:
            return _configuration_error_body(exc.code, exc.message)

        try:
            tools = self._gateway.list_tools(correlation_id=correlation_id)
        except ToolError as exc:
            return _gateway_configuration_error(exc, agent_name=self._agent_name)
        try:
            exposed = frozenset(
                tool.name
                for tool in adk_bridge.allowlisted_tools(tools, self._allowlist)
            )
            # ``ToolDefinition`` is a frozen dataclass while the delivered
            # ``ToolSchemaSource`` protocol declares mutable attributes; the
            # attributes read identically, so cast at the boundary.
            prefix = prompt.build_static_prefix(
                cast("Sequence[prompt.ToolSchemaSource]", tools),
                allowlist=self._allowlist,
            )
        except (TypeError, ValueError):
            return _configuration_error_body(
                GATEWAY_UNAVAILABLE_CODE,
                f"agent {self._agent_name}: the tool gateway returned an "
                "invalid tool list",
            )

        gate = self.tool_gate(
            caller=caller,
            correlation_id=correlation_id,
            caller_token=caller_token,
            session_id=session_key,
            allowlist=self._allowlist,
            exposed_tools=exposed,
        )

        # 6-8. trace, turn through the gate, one-hop provider fallback
        try:
            final_text, used_profile = self._run_turn_with_fallback(
                resolved=resolved,
                primary_model=primary_model,
                prefix=prefix,
                gate=gate,
                caller=caller,
                message=envelope.message,
                session_key=session_key,
                correlation_id=correlation_id,
            )
        except profile.ConfigurationError as exc:
            return _configuration_error_body(exc.code, exc.message)

        # 9. compose the response envelope
        status: errors.TurnStatus = "ok"
        confirmation_block: errors.ConfirmationBlock | None = None
        refusal_block: errors.RefusalBlock | None = None
        if gate.confirmation is not None:
            pending = gate.confirmation
            status = "confirmation_required"
            confirmation_block = errors.ConfirmationBlock.model_validate(
                prompt.build_confirmation_block(
                    confirmation_id=pending.id,
                    tool=pending.tool,
                    arguments=pending.arguments,
                    expires_at=pending.expiresAt,
                )
            )
        elif gate.refusal is not None:
            status = "refused"
            refusal_block = gate.refusal

        response = errors.ResponseEnvelope(
            agent=self._agent_name,
            sessionId=session_id,
            correlationId=correlation_id,
            status=status,
            profile=used_profile,
            answer=final_text if final_text else None,
            confirmation=confirmation_block,
            refusal=refusal_block,
        )
        return response.to_body()

    # -- pipeline helpers --------------------------------------------------

    def _verify_caller(
        self, headers: Mapping[str, str], config: AuthConfig
    ) -> tuple[Caller, str]:
        token = extract_bearer_token(headers.get("authorization"))
        if token is None:
            _raise_unauthorized()
        try:
            caller = verify_user_access_token(token, config)
        except AuthenticationError:
            _raise_unauthorized()
        return caller, token

    def _fetch_credential(self, reference: str) -> str:
        """Fetch one provider credential through the seam or the secret cache."""
        seam = self._deps.secrets
        if seam is not None:
            try:
                return seam(reference)
            except secrets_cache.SecretFetchError:
                raise
            except Exception as exc:
                raise secrets_cache.SecretFetchError(
                    "SecretStoreUnavailable", reference
                ) from exc
        return secrets_cache.get_secret_value(reference).get_secret_value()

    def _build_model(
        self, resolved: profile.ResolvedProfile, credential: str
    ) -> BaseLlm:
        """Build the ADK model for one resolved profile (never cached)."""
        factory = self._deps.model_factory
        if factory is not None:
            return factory(resolved, credential)
        return model.build_model(resolved, secrets_reader=lambda _reference: credential)

    def _run_turn_with_fallback(
        self,
        *,
        resolved: profile.ResolvedProfile,
        primary_model: BaseLlm,
        prefix: str,
        gate: ToolGate,
        caller: Caller,
        message: str,
        session_key: str,
        correlation_id: str,
    ) -> tuple[str, str]:
        """Run the turn on the primary model, one hop on provider failure only."""
        primary_name = resolved.profileName
        try:
            final_text = self._invoke_turn(
                primary_model,
                profile_name=primary_name,
                prefix=prefix,
                gate=gate,
                caller=caller,
                message=message,
                session_key=session_key,
                correlation_id=correlation_id,
            )
        except profile.ConfigurationError:
            raise
        except Exception as exc:  # noqa: BLE001 — classified below
            category = model.classify_provider_failure(exc)
            if category is None:
                raise profile.ConfigurationError(
                    "ModelProviderConfigError",
                    f"model provider rejected the call for profile "
                    f"'{primary_name}'; no fallback was attempted",
                ) from None
            return self._run_fallback(
                resolved=resolved,
                category=category,
                prefix=prefix,
                gate=gate,
                caller=caller,
                message=message,
                session_key=session_key,
                correlation_id=correlation_id,
            )
        return final_text, primary_name

    def _run_fallback(
        self,
        *,
        resolved: profile.ResolvedProfile,
        category: str,
        prefix: str,
        gate: ToolGate,
        caller: Caller,
        message: str,
        session_key: str,
        correlation_id: str,
    ) -> tuple[str, str]:
        primary_name = resolved.profileName
        fallback_name = resolved.fallbackProfileName
        if not fallback_name or not fallback_name.strip():
            raise profile.ConfigurationError(
                "ModelProviderUnavailable",
                f"model provider for profile '{primary_name}' failed ({category}) "
                "and no fallback profile is declared",
            )

        fallback_profile: profile.ResolvedProfile | None = None
        fallback_failure: str | None = None
        try:
            fallback_profile = profile.resolve_profile(
                profile_name=fallback_name,
                correlation_id=correlation_id,
                agent=self._agent_name,
                token_provider=self._deps.token_provider,
                http=self._deps.http,
            )
        except profile.ConfigurationError as exc:
            fallback_failure = (
                f"model profile '{fallback_name}' failed with {exc.code}: {exc.message}"
            )
        except Exception as exc:  # noqa: BLE001 — name only the failure type
            fallback_failure = (
                f"model profile '{fallback_name}' is unavailable ({type(exc).__name__})"
            )

        fallback_model: BaseLlm | None = None
        if fallback_profile is not None:
            try:
                fallback_credential = self._fetch_credential(
                    fallback_profile.secretReference
                )
                fallback_model = self._build_model(
                    fallback_profile, fallback_credential
                )
            except (
                profile.ConfigurationError,
                secrets_cache.SecretFetchError,
            ) as exc:
                fallback_failure = (
                    f"model profile '{fallback_profile.profileName}' failed with "
                    f"{exc.code}: {exc.message}"
                )

        if fallback_profile is None or fallback_model is None:
            model._emit_fallback_observability(
                agent=self._agent_name,
                correlation_id=correlation_id,
                primary_profile=primary_name,
                fallback_profile=fallback_name,
                primary_error_category=category,
                result="failed",
            )
            raise profile.ConfigurationError(
                "FallbackProfileUnresolvable",
                f"model provider for profile '{primary_name}' failed ({category}); "
                f"fallback profile '{fallback_name}' could not be resolved: "
                f"{fallback_failure}",
            )

        used_name = fallback_profile.profileName
        try:
            final_text = self._invoke_turn(
                fallback_model,
                profile_name=used_name,
                prefix=prefix,
                gate=gate,
                caller=caller,
                message=message,
                session_key=session_key,
                correlation_id=correlation_id,
                metadata={"fallback_profile": used_name},
            )
        except Exception as exc:  # noqa: BLE001 — classified below
            model._emit_fallback_observability(
                agent=self._agent_name,
                correlation_id=correlation_id,
                primary_profile=primary_name,
                fallback_profile=used_name,
                primary_error_category=category,
                result="failed",
            )
            fallback_category = model.classify_provider_failure(exc)
            if fallback_category is None:
                raise profile.ConfigurationError(
                    "ModelProviderConfigError",
                    f"fallback model provider rejected the call for profile "
                    f"'{used_name}' after primary profile '{primary_name}' "
                    f"failed ({category})",
                ) from None
            raise profile.ConfigurationError(
                "ModelProviderUnavailable",
                f"model provider for profile '{primary_name}' failed ({category}); "
                f"fallback profile '{used_name}' also failed ({fallback_category})",
            ) from None

        model._emit_fallback_observability(
            agent=self._agent_name,
            correlation_id=correlation_id,
            primary_profile=primary_name,
            fallback_profile=used_name,
            primary_error_category=category,
            result="ok",
        )
        return final_text, used_name

    def _invoke_turn(
        self,
        model_instance: BaseLlm,
        *,
        profile_name: str,
        prefix: str,
        gate: ToolGate,
        caller: Caller,
        message: str,
        session_key: str,
        correlation_id: str,
        metadata: Mapping[str, str] | None = None,
    ) -> str:
        """Run one ADK turn inside the tracing scope and return the final text."""
        wrapper = _UsageRecordingLlm(inner=model_instance)
        application = adk_bridge.build_app(
            client=self._gateway,
            model=wrapper,
            system_instruction=prefix,
            executor=gate,
            correlation_id=correlation_id,
            allowlist=self._allowlist,
        )
        request_context = AgentRequestContext(
            agent_name=self._agent_name,
            operation=OPERATION,
            correlation_id=correlation_id,
            user_id=caller.subject,
            session_id=session_key,
            model_profile=profile_name,
            user_input=message,
            metadata=metadata,
        )
        new_message = types.Content(role="user", parts=[types.Part(text=message)])

        async def drive() -> str:
            existing = await self._session_service.get_session(
                app_name=application.name,
                user_id=caller.subject,
                session_id=session_key,
            )
            if existing is None:
                await self._session_service.create_session(
                    app_name=application.name,
                    user_id=caller.subject,
                    session_id=session_key,
                )
            runner = Runner(app=application, session_service=self._session_service)
            final_text = ""
            reported = False
            async for event in run_agent(
                self._tracing_handle, request_context, runner, new_message
            ):
                text = _final_response_text(event)
                if text is not None:
                    final_text = text
                if (
                    event.is_final_response()
                    and not reported
                    and wrapper.last_usage is not None
                ):
                    reported = True
                    usage = wrapper.last_usage
                    self._report_cache_usage(
                        usage,
                        profile_name=profile_name,
                        correlation_id=correlation_id,
                    )
                    _update_trace_usage(self._tracing_handle, usage)
            return final_text

        return asyncio.run(drive())

    def _report_cache_usage(
        self, usage: CacheUsage, *, profile_name: str, correlation_id: str
    ) -> None:
        """Log one ``model_usage`` record and emit the cache-usage metrics."""
        _logger.info(
            "model_usage",
            extra={
                "event": "model_usage",
                "agent": self._agent_name,
                "correlation_id": correlation_id,
                "model_profile": profile_name,
                "input_tokens": usage.input_tokens,
                "cache_read_input_tokens": usage.cache_read_input_tokens,
                "cache_creation_input_tokens": usage.cache_creation_input_tokens,
                "cache_ratio": round(usage.cache_ratio, 4),
            },
        )
        _publish_metrics(
            dimensions={"Agent": self._agent_name, "ModelProfile": profile_name},
            metrics=[
                ("ModelInputTokens", "Count", usage.input_tokens),
                ("ModelCacheReadTokens", "Count", usage.cache_read_input_tokens),
            ],
        )


# -- process-level composition and the module entry points ------------------

_default_tracing: TracingHandle | None = None
_default_runtime: Runtime | None = None


def _default_tracing_handle() -> TracingHandle:
    """``setup_tracing`` once per process (fail-open, design › Per-request wiring)."""
    global _default_tracing
    if _default_tracing is None:
        _default_tracing = setup_tracing()
    return _default_tracing


def _get_default_runtime() -> Runtime:
    global _default_runtime
    if _default_runtime is None:
        _default_runtime = Runtime()
    return _default_runtime


def accept_confirmation(
    request: confirmation.ConfirmationRequest,
    *,
    store: confirmation.ConfirmationStore | None = None,
) -> confirmation.AcceptedConfirmation | None:
    """The only entry that moves a pending proposal to an accepted confirmation.

    Called by :meth:`Runtime.handle` only after the user token is verified.
    """
    resolved_store = (
        store if store is not None else _get_default_runtime().confirmation_store
    )
    return confirmation.accept_confirmation(request, resolved_store)


def handle_request(invocation: InvocationRequest) -> dict[str, Any]:
    """The handler wired into ``runtime.app`` (``POST /invocations``)."""
    return _get_default_runtime().handle(invocation)


def reset_default_runtime() -> None:
    """Drop the process-level runtime and tracing handle (test teardown)."""
    global _default_runtime, _default_tracing
    _default_runtime = None
    _default_tracing = None
