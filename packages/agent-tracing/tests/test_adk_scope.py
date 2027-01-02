"""Task 2.4 tests: agent_trace_scope + run_agent with a stub async runner.

Covers the design's Test design hooks: trace id equals
create_trace_id(seed=correlation_id); user/session/tags/metadata set; root
input is the user message only; disabled handle emits nothing; the final
response is recorded as root output; flush_on_request in finally; and no
dispatch span of its own (duplicate-node rule).
"""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from galaxy_agent_tracing.adk import (
    AgentRequestContext,
    agent_trace_scope,
    run_agent,
)
from galaxy_agent_tracing.setup import TracingHandle

REQUEST = AgentRequestContext(
    agent_name="order-intake",
    operation="chat",
    correlation_id="corr-123",
    user_id="u-1",
    session_id="sess-1",
    order_id="po-1",
    model_profile="fast",
    user_input="what is the status of order po-1?",
)


class _FakeClient:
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


class _StubRunner:
    def __init__(self, events: list[Any]) -> None:
        self.events = events
        self.calls: list[tuple[str, str, Any]] = []

    async def run_async(
        self, *, user_id: str, session_id: str, new_message: Any
    ) -> Any:
        self.calls.append((user_id, session_id, new_message))
        for event in self.events:
            yield event


class _FakeEvent:
    def __init__(self, *, final: bool = False, text: str | None = None) -> None:
        self._final = final
        self.content = (
            SimpleNamespace(parts=[SimpleNamespace(text=text)])
            if text is not None
            else None
        )

    def is_final_response(self) -> bool:
        return self._final


@pytest.fixture()
def _propagate(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []

    @contextmanager
    def fake_propagate(**kwargs: Any) -> Any:
        recorded.append(kwargs)
        yield

    monkeypatch.setattr("galaxy_agent_tracing.adk.propagate_attributes", fake_propagate)
    return recorded


def _handle(client: _FakeClient | None = None, **kwargs: Any) -> TracingHandle:
    return TracingHandle(enabled=True, client=client, **kwargs)


# --- agent_trace_scope --------------------------------------------------------


def test_trace_id_is_seeded_from_correlation_id(
    _propagate: list[dict[str, Any]],
) -> None:
    client = _FakeClient()
    with agent_trace_scope(_handle(client), REQUEST) as scope:
        pass
    assert scope.enabled is True
    assert scope.trace_id == "trace-corr-123"
    assert client.trace_id_seeds == ["corr-123"]


def test_root_span_shape_and_user_message_input(
    _propagate: list[dict[str, Any]],
) -> None:
    client = _FakeClient()
    with agent_trace_scope(_handle(client), REQUEST):
        pass
    assert len(client.observations) == 1
    obs = client.observations[0]
    assert obs["as_type"] == "span"
    assert obs["name"] == "order-intake:chat"
    assert obs["trace_context"] == {"trace_id": "trace-corr-123"}
    # The trace input is the user message only — not internal call arguments
    # (spec: "Trace input excludes internal call arguments").
    assert obs["input"] == {"user_message": "what is the status of order po-1?"}


def test_propagate_attributes_set_user_session_tags_metadata(
    _propagate: list[dict[str, Any]],
) -> None:
    with agent_trace_scope(_handle(_FakeClient()), REQUEST):
        pass
    assert len(_propagate) == 1
    attrs = _propagate[0]
    assert attrs["trace_name"] == "order-intake:chat"
    assert attrs["user_id"] == "u-1"
    assert attrs["session_id"] == "sess-1"
    assert attrs["tags"] == [
        "source=product-agent",
        "agent=order-intake",
        "environment=dev",
    ]
    assert attrs["metadata"] == {
        "correlation_id": "corr-123",
        "order_id": "po-1",
        "model_profile": "fast",
    }
    assert attrs["environment"] == "dev"


def test_metadata_omits_absent_optional_fields(
    _propagate: list[dict[str, Any]],
) -> None:
    request = AgentRequestContext(
        agent_name="galaxy-copilot",
        operation="chat",
        correlation_id="corr-9",
        user_id="u-2",
        session_id="sess-2",
    )
    with agent_trace_scope(_handle(_FakeClient()), request):
        pass
    assert _propagate[0]["metadata"] == {"correlation_id": "corr-9"}


def test_metadata_merges_request_metadata_alongside_canonical_keys(
    _propagate: list[dict[str, Any]],
) -> None:
    request = AgentRequestContext(
        agent_name="sample-agent",
        operation="chat",
        correlation_id="corr-123",
        user_id="u-1",
        session_id="sess-1",
        order_id="po-1",
        model_profile="fast",
        metadata={"cache_read_input_tokens": "600", "cache_ratio": "0.50"},
    )
    with agent_trace_scope(_handle(_FakeClient()), request):
        pass
    assert _propagate[0]["metadata"] == {
        "correlation_id": "corr-123",
        "order_id": "po-1",
        "model_profile": "fast",
        "cache_read_input_tokens": "600",
        "cache_ratio": "0.50",
    }


def test_metadata_none_preserves_delivered_attribute_set(
    _propagate: list[dict[str, Any]],
) -> None:
    request = AgentRequestContext(
        agent_name="order-intake",
        operation="chat",
        correlation_id="corr-123",
        user_id="u-1",
        session_id="sess-1",
        order_id="po-1",
        model_profile="fast",
        user_input="what is the status of order po-1?",
        metadata=None,
    )
    with agent_trace_scope(_handle(_FakeClient()), request):
        pass
    attrs = _propagate[0]
    assert attrs["metadata"] == {
        "correlation_id": "corr-123",
        "order_id": "po-1",
        "model_profile": "fast",
    }


def test_disabled_handle_emits_nothing(_propagate: list[dict[str, Any]]) -> None:
    handle = TracingHandle(enabled=False)
    with agent_trace_scope(handle, REQUEST) as scope:
        pass
    assert scope.enabled is False
    assert scope.trace_id is None
    assert _propagate == []  # no spans, no attribute propagation


# --- run_agent ------------------------------------------------------------------


def _collect(
    handle: TracingHandle, request: AgentRequestContext, runner: _StubRunner, msg: Any
) -> list[Any]:
    async def go() -> list[Any]:
        return [event async for event in run_agent(handle, request, runner, msg)]

    return asyncio.run(go())


def test_run_agent_wraps_run_async_and_records_final_output(
    _propagate: list[dict[str, Any]],
) -> None:
    client = _FakeClient()
    events = [_FakeEvent(), _FakeEvent(final=True, text="Order po-1 is in progress.")]
    runner = _StubRunner(events)
    msg = SimpleNamespace(role="user")

    collected = _collect(_handle(client), REQUEST, runner, msg)

    assert collected == events  # every event yielded through, in order
    assert runner.calls == [("u-1", "sess-1", msg)]  # run_async attribution
    assert client.updates == [{"output": "Order po-1 is in progress."}]
    # No dispatch span of its own: exactly the one request root.
    assert len(client.observations) == 1


def test_run_agent_disabled_still_runs_and_emits_nothing(
    _propagate: list[dict[str, Any]],
) -> None:
    events = [_FakeEvent(final=True, text="answer")]
    runner = _StubRunner(events)
    collected = _collect(TracingHandle(enabled=False), REQUEST, runner, "msg")
    assert collected == events
    assert len(runner.calls) == 1
    assert _propagate == []


def test_run_agent_flush_on_request_in_finally(
    _propagate: list[dict[str, Any]],
) -> None:
    client = _FakeClient()
    handle = _handle(client, flush_on_request=True)
    runner = _StubRunner([_FakeEvent(final=True, text="ok")])
    _collect(handle, REQUEST, runner, "msg")
    assert client.flush_count == 1


def test_run_agent_flushes_even_when_runner_raises(
    _propagate: list[dict[str, Any]],
) -> None:
    client = _FakeClient()
    handle = _handle(client, flush_on_request=True)

    class _BrokenRunner:
        async def run_async(
            self, *, user_id: str, session_id: str, new_message: Any
        ) -> Any:
            raise RuntimeError("agent boom")
            yield  # pragma: no cover

    with pytest.raises(RuntimeError):
        _collect(handle, REQUEST, _BrokenRunner(), "msg")  # type: ignore[arg-type]
    assert client.flush_count == 1


def test_run_agent_no_flush_by_default(_propagate: list[dict[str, Any]]) -> None:
    client = _FakeClient()
    runner = _StubRunner([_FakeEvent(final=True, text="ok")])
    _collect(_handle(client), REQUEST, runner, "msg")
    assert client.flush_count == 0
