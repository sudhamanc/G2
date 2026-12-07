"""Per-request ADK wiring (design › Per-request wiring).

``run_agent`` is the only sanctioned ADK entry point: it wraps
``runner.run_async(user_id=..., session_id=...)`` — the sync ``runner.run()``
runs on a background thread and loses OTel context (see testing.py guard).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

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
    """Resolved profile NAME (never a model id)."""

    user_input: str = ""
    """The user's request text → trace input."""


@dataclass(frozen=True, slots=True)
class AgentTraceScope:
    """What agent_trace_scope yields; trace_id is None when disabled."""

    trace_id: str | None

    enabled: bool


@contextmanager
def agent_trace_scope(
    handle: TracingHandle, request: AgentRequestContext
) -> Iterator[AgentTraceScope]:
    """Open the request root span with the deterministic trace id (task 2.4)."""
    raise NotImplementedError
    yield AgentTraceScope(trace_id=None, enabled=False)  # pragma: no cover


async def run_agent(
    handle: TracingHandle,
    request: AgentRequestContext,
    runner: Runner,
    new_message: types.Content,
) -> AsyncIterator[Event]:
    """The mandated ADK entry point (task 2.4)."""
    raise NotImplementedError
    yield  # pragma: no cover  (unreachable; keeps this an async generator)
