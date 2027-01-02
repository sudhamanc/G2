"""Per-request ADK wiring (design › Per-request wiring).

``run_agent`` is the only sanctioned ADK entry point: it wraps
``runner.run_async(user_id=..., session_id=...)`` — the sync ``runner.run()``
runs on a background worker thread and loses OTel context (current Langfuse
ADK docs), which is what the :func:`galaxy_agent_tracing.testing.
find_sync_runner_calls` guard rejects.

**No dispatch span of its own** (duplicate-node rule): ``agent_trace_scope``
is the request root carrying the deterministic trace id, and the ADK agent /
Workflow spans nest under it automatically via the OpenInference ADK
instrumentation — a parent/child relationship, never a sibling
dispatch+execution duplication.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from langfuse import propagate_attributes

from galaxy_agent_tracing.setup import TracingHandle

if TYPE_CHECKING:
    from google.adk.events import Event
    from google.adk.runners import Runner
    from google.genai import types


@dataclass(frozen=True, slots=True)
class AgentRequestContext:
    """Everything the trace scope needs to know about one agent request."""

    agent_name: str
    """e.g. "order-intake", "galaxy-copilot"."""

    operation: str
    """e.g. "chat", "status-report"."""

    correlation_id: str
    """The request's X-Correlation-Id → deterministic trace id seed."""

    user_id: str
    """Cognito sub claim of the acting user."""

    session_id: str
    """ADK session id (conversation grouping)."""

    order_id: str | None = None

    model_profile: str | None = None
    """Resolved profile NAME (never a model id, AGENTS.md §2.5)."""

    user_input: str = ""
    """The user's request text → trace input."""

    metadata: Mapping[str, str] | None = None
    """Optional extra trace metadata (e.g. ``cache_read_input_tokens``,
    ``cache_ratio``), merged alongside the canonical keys. The canonical
    ``correlation_id``/``order_id``/``model_profile`` keys always win."""


@dataclass(frozen=True, slots=True)
class AgentTraceScope:
    """What :func:`agent_trace_scope` yields; ``trace_id`` is None when disabled."""

    trace_id: str | None

    enabled: bool


@contextmanager
def agent_trace_scope(handle: TracingHandle, request: AgentRequestContext) -> Any:
    """Open the request root span with the deterministic trace id.

    When ``handle.enabled``: trace id = ``create_trace_id(seed=correlation_id)``
    (deterministic, recomputable from the CloudWatch/X-Ray correlation id);
    root span ``<agent>:<operation>`` with the user message as input;
    ``propagate_attributes`` sets trace name, user_id, session_id, tags
    (``source=product-agent``, ``agent=``, ``environment=``) and metadata
    (``correlation_id``, ``order_id``, ``model_profile``, plus any
    ``AgentRequestContext.metadata`` entries) on every observation in scope.
    When disabled: a no-op scope, no spans, no client calls.

    Deviation from the design sketch (recorded 2026-12-07): the sketch sets
    ``langfuse.environment`` via ``root.set_attribute(...)``; the installed
    SDK v5.3.0 ``LangfuseSpan`` does not expose ``set_attribute``, so the
    environment rides ``propagate_attributes(environment=...)`` — the
    sanctioned API, which sets the same attribute on every span in scope.
    """
    if not handle.enabled or handle.client is None:
        yield AgentTraceScope(trace_id=None, enabled=False)
        return

    trace_id: str = handle.client.create_trace_id(seed=request.correlation_id)
    trace_name = f"{request.agent_name}:{request.operation}"
    with handle.client.start_as_current_observation(
        as_type="span",
        name=trace_name,
        trace_context={"trace_id": trace_id},
        input={"user_message": request.user_input},
    ):
        metadata: dict[str, Any] = dict(request.metadata or {})
        metadata["correlation_id"] = request.correlation_id
        if request.order_id:
            metadata["order_id"] = request.order_id
        if request.model_profile:
            metadata["model_profile"] = request.model_profile
        with propagate_attributes(
            trace_name=trace_name,
            user_id=request.user_id,
            session_id=request.session_id,
            tags=[
                "source=product-agent",
                f"agent={request.agent_name}",
                f"environment={handle.environment}",
            ],
            metadata=metadata,
            environment=handle.environment,
        ):
            yield AgentTraceScope(trace_id=trace_id, enabled=True)


def _final_response_text(event: Any) -> str | None:
    """The text of a final-response event, or None."""
    if not event.is_final_response():
        return None
    content = getattr(event, "content", None)
    if content is None:
        return None
    parts = getattr(content, "parts", None) or []
    texts: list[str] = [p.text for p in parts if getattr(p, "text", None)]
    if not texts:
        return None
    return texts[-1]


async def run_agent(
    handle: TracingHandle,
    request: AgentRequestContext,
    runner: Runner,
    new_message: types.Content,
) -> AsyncIterator[Event]:
    """The mandated ADK entry point (design › Per-request wiring).

    Wraps ``async for event in runner.run_async(user_id=...,
    session_id=..., new_message=new_message)`` inside
    :func:`agent_trace_scope`; records the final response text as the root
    observation's output; when ``handle.flush_on_request``, flushes in a
    ``finally`` (bounded, caught). Never calls the sync ``runner.run()``.
    """
    try:
        with agent_trace_scope(handle, request):
            final_text: str | None = None
            async for event in runner.run_async(
                user_id=request.user_id,
                session_id=request.session_id,
                new_message=new_message,
            ):
                text = _final_response_text(event)
                if text is not None:
                    final_text = text
                yield event
            if final_text is not None and handle.enabled and handle.client is not None:
                handle.client.update_current_span(output=final_text)
    finally:
        if handle.flush_on_request:
            handle.flush()
