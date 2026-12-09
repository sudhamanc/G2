"""Reference adoption example (task 2.6): a minimal traced agent.

This is the demo's "product agent answers an order status question" agent, in
the ``tests/stubs/order-intake`` stub style: a stub order store and a stub
async runner stand in for the real ADK agent + LLM so the adoption path runs
end to end offline.

**Adoption with zero tracing code of its own:** the module only makes the
foundation's adoption calls — ``setup_tracing`` at startup and
``AgentRequestContext`` + ``run_agent`` per request. Everything else (trace
ids, attribution, masking, export) belongs to the foundation.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, ClassVar

from galaxy_agent_tracing import (
    AgentRequestContext,
    TracingHandle,
    run_agent,
    setup_tracing,
)

APP_NAME = "order-intake-example"


@dataclass(frozen=True, slots=True)
class StubEvent:
    """A stub ADK-style event (the real agent emits google.adk Event)."""

    text: str
    final: bool = False

    def is_final_response(self) -> bool:
        return self.final

    @property
    def content(self) -> SimpleNamespace:
        return SimpleNamespace(parts=[SimpleNamespace(text=self.text)])


class StubOrderStore:
    """The stubbed order API the agent 'calls' (tests/stubs/order-intake style)."""

    _STATUSES: ClassVar[dict[str, str]] = {
        "po-1": "in_progress",
        "po-2": "completed",
    }

    def status_of(self, order_id: str) -> str:
        return self._STATUSES.get(order_id, "unknown")


class StubRunner:
    """A stub async runner: the ADK ``runner.run_async`` shape, offline.

    Answers "what is the status of order po-1?" from the stub order store.
    The sync ``run()`` deliberately does not exist — ``run_agent`` is the only
    sanctioned entry point and only iterates ``run_async``.
    """

    def __init__(self, store: StubOrderStore) -> None:
        self._store = store

    async def run_async(
        self, *, user_id: str, session_id: str, new_message: Any
    ) -> AsyncIterator[StubEvent]:
        text = str(getattr(new_message, "text", new_message))
        order_id = _extract_order_id(text)
        status = self._store.status_of(order_id) if order_id else "unknown"
        yield StubEvent(text=f"Order {order_id} is {status}.")
        yield StubEvent(text=f"Order {order_id} is {status}.", final=True)


def _extract_order_id(text: str) -> str | None:
    for token in text.split():
        if token.lower().startswith("po-"):
            return token.rstrip("?.!")
    return None


def build_handle() -> TracingHandle:
    """Startup adoption: one setup call, credentials from the secret store."""
    return setup_tracing()


async def answer_order_status(
    handle: TracingHandle,
    *,
    correlation_id: str,
    user_id: str,
    session_id: str,
    order_id: str | None,
    model_profile: str,
    question: str,
) -> list[StubEvent]:
    """Per-request adoption: build the context, iterate ``run_agent``."""
    runner = StubRunner(StubOrderStore())
    request = AgentRequestContext(
        agent_name="order-intake",
        operation="chat",
        correlation_id=correlation_id,
        user_id=user_id,
        session_id=session_id,
        order_id=order_id,
        model_profile=model_profile,
        user_input=question,
    )
    new_message = SimpleNamespace(role="user", text=question)
    return [event async for event in run_agent(handle, request, runner, new_message)]
