"""Task 2.6 integration test: the reference adoption example, end to end offline.

Runs ``packages/agent-tracing-example`` through the real ``setup_tracing``
path (moto secret + injected fake export) and asserts the trace shape:
deterministic trace id, model-profile metadata, user message as input — and
that the example itself contains no tracing code beyond the adoption calls
(the one-line sync-runner guard passes over its source).
"""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from galaxy_agent_tracing_example.agent import answer_order_status
from langfuse import Langfuse

from galaxy_agent_tracing import TracingConfig, setup_tracing
from galaxy_agent_tracing.testing import find_sync_runner_calls

EXAMPLE_SRC = (
    Path(__file__).resolve().parents[1].parent
    / "agent-tracing-example"
    / "src"
    / "galaxy_agent_tracing_example"
    / "agent.py"
)

QUESTION = "what is the status of order po-1?"


class _RecordingClient:
    """Fake/stub export: records what the foundation would have exported."""

    def __init__(self) -> None:
        self.observations: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    def create_trace_id(self, *, seed: str | None = None) -> str:
        # The real deterministic SDK function — the trace id is recomputable
        # from the correlation id exactly as in production.
        return Langfuse.create_trace_id(seed=seed)

    @contextmanager
    def start_as_current_observation(self, **kwargs: Any) -> Any:
        self.observations.append(kwargs)
        yield object()

    def update_current_span(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def flush(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


@pytest.fixture()
def _propagate(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []

    @contextmanager
    def fake_propagate(**kwargs: Any) -> Any:
        recorded.append(kwargs)
        yield

    monkeypatch.setattr("galaxy_agent_tracing.adk.propagate_attributes", fake_propagate)
    return recorded


def _run_example(handle: Any) -> list[Any]:
    async def go() -> list[Any]:
        return await answer_order_status(
            handle,
            correlation_id="corr-123",
            user_id="u-1",
            session_id="sess-1",
            order_id="po-1",
            model_profile="fast",
            question=QUESTION,
        )

    return asyncio.run(go())


def test_example_emits_trace_shaped_result_offline(
    _propagate: list[dict[str, Any]],
) -> None:
    from moto import mock_aws

    client = _RecordingClient()
    with mock_aws():
        import boto3

        boto3.client("secretsmanager", region_name="us-east-2").create_secret(
            Name="galaxy/langfuse",
            SecretString=json.dumps(
                {
                    "publicKey": "pk-lf-test-public-0000",
                    "secretKey": "sk-lf-test-secret-0000",
                    "baseUrl": "https://us.cloud.langfuse.com",
                }
            ),
        )
        handle = setup_tracing(
            TracingConfig(),
            client_factory=lambda config, creds: client,
            instrumentor=lambda: True,
        )
        events = _run_example(handle)

    # The agent answered normally (stub order store).
    assert [e.text for e in events] == ["Order po-1 is in_progress."] * 2

    # Deterministic trace id: seeded from the correlation id, recomputable.
    assert len(client.observations) == 1
    obs = client.observations[0]
    expected_trace_id = Langfuse.create_trace_id(seed="corr-123")
    assert obs["trace_context"] == {"trace_id": expected_trace_id}
    assert obs["name"] == "order-intake:chat"

    # The user message is the trace input — not internal call arguments.
    assert obs["input"] == {"user_message": QUESTION}

    # Model-profile metadata + correlation attribution.
    assert len(_propagate) == 1
    attrs = _propagate[0]
    assert attrs["metadata"]["model_profile"] == "fast"
    assert attrs["metadata"]["correlation_id"] == "corr-123"
    assert attrs["metadata"]["order_id"] == "po-1"
    assert attrs["user_id"] == "u-1"
    assert attrs["session_id"] == "sess-1"
    assert "source=product-agent" in attrs["tags"]

    # The final response was recorded as the root observation's output.
    assert client.updates == [{"output": "Order po-1 is in_progress."}]


def test_example_disabled_config_emits_nothing_and_still_answers(
    _propagate: list[dict[str, Any]],
) -> None:
    handle = setup_tracing(TracingConfig(enabled=False))
    events = _run_example(handle)
    assert [e.text for e in events] == ["Order po-1 is in_progress."] * 2
    assert _propagate == []  # no spans, no attribute propagation


def test_example_contains_no_tracing_code_beyond_adoption_calls() -> None:
    # The one-line adoption guard passes over the example's own source: no
    # hand-rolled sync runner, only the sanctioned run_agent path.
    assert find_sync_runner_calls(EXAMPLE_SRC.read_text()) == []
    source = EXAMPLE_SRC.read_text()
    # The example's only foundation touchpoints are the adoption calls.
    assert "setup_tracing" in source
    assert "run_agent" in source
    # No masking/export code of its own — that belongs to the foundation.
    assert "galaxy_agent_tracing.masking" not in source
    assert "mask_otel_spans" not in source
