"""Unit tests for the shared runtime EMF metric emitter (F12 / F13).

Design › Profile resolution to LiteLLM › fallback observability and ›
cache-usage surfacing, design › Audit record schema, review-code findings
F12 (Powertools ``Metrics`` class-level shared state, concurrent emissions,
order-dependent regression test) and F13 (one emitter instead of three copies).

* One emitter publishes one complete EMF metric set per event and never
  touches a foreign ``Metrics`` buffer (``galaxy_common``'s handler metrics)
  nor relies on the Powertools class-level metric/dimension dicts.
* Two concurrent emissions produce two complete, correctly-dimensioned EMF
  documents with no loss and no ``PowertoolsUserWarning``.
* A recording seam installed at a module ``_metrics`` attribute still receives
  the add -> flush -> clear contract.
* All three runtime call sites (fallback, cache usage, audit write failure)
  route through the one shared emitter.
"""

from __future__ import annotations

import importlib
import json
import threading
from collections.abc import Mapping, Sequence
from types import ModuleType
from typing import Any

import pytest
from aws_lambda_powertools import Metrics
from aws_lambda_powertools.metrics.base import PowertoolsUserWarning
from galaxy_agent_tracing import TracingHandle
from galaxy_agent_tracing.usage import CacheUsage

from galaxy_sample_agent.runtime import audit
from galaxy_sample_agent.runtime import entrypoint as entrypoint_module
from galaxy_sample_agent.runtime import model as model_module

CORRELATION = "corr-metrics-1"
ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def _metrics_module() -> ModuleType:
    """Import the shared emitter lazily so the first red run is a test fail."""
    return importlib.import_module("galaxy_sample_agent.runtime.metrics")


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


class RecordingSink:
    """Metrics seam double recording the add -> flush -> clear contract."""

    def __init__(self) -> None:
        self.dimensions: list[tuple[str, str]] = []
        self.metrics: list[tuple[str, str, float]] = []
        self.emissions: list[tuple[str, str, float, dict[str, str]]] = []
        self.flushes = 0
        self.clears = 0
        self._dimensions: dict[str, str] = {}

    def add_dimension(self, name: str, value: str) -> None:
        self.dimensions.append((name, value))
        self._dimensions[name] = value

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.metrics.append((name, unit, value))
        self.emissions.append((name, unit, value, dict(self._dimensions)))

    def flush_metrics(self) -> None:
        self.flushes += 1

    def clear_metrics(self) -> None:
        self.clears += 1
        self._dimensions.clear()


def test_metrics__emission_ignores_a_foreign_metrics_buffer_and_emits_its_own_document(
    capsys: pytest.CaptureFixture[str], recwarn: pytest.WarningsRecorder
) -> None:
    metrics_module = _metrics_module()
    foreign = Metrics(namespace="OtherNamespace", service="other-service")
    foreign.add_metric("HandlerInvocation", "Count", 1)
    try:
        metrics_module.publish_metric_set(
            seam=None,
            dimensions={"Agent": "sample-agent", "ModelProfile": "fast"},
            metrics=[("ModelInputTokens", "Count", 2000)],
        )

        documents = _emf_documents(capsys.readouterr().out)
        assert len(documents) == 1
        document = documents[0]
        definition = document["_aws"]["CloudWatchMetrics"][0]
        assert definition["Namespace"] == "Galaxy"
        assert [metric["Name"] for metric in definition["Metrics"]] == [
            "ModelInputTokens"
        ]
        assert document["Agent"] == "sample-agent"
        assert document["ModelProfile"] == "fast"
        assert document["ModelInputTokens"] == [2000.0]
        assert "HandlerInvocation" not in document
        # The foreign class-level buffer is neither flushed nor cleared.
        assert "HandlerInvocation" in foreign.provider.metric_set
        assert not any(
            isinstance(warning.message, PowertoolsUserWarning)
            for warning in recwarn.list
        )
    finally:
        foreign.clear_metrics()


def test_metrics__two_threads_emit_two_complete_correctly_dimensioned_documents(
    capsys: pytest.CaptureFixture[str], recwarn: pytest.WarningsRecorder
) -> None:
    metrics_module = _metrics_module()
    barrier = threading.Barrier(2)
    failures: list[BaseException] = []

    def emit(profile: str, metric_name: str, value: float) -> None:
        try:
            barrier.wait(timeout=5)
            metrics_module.publish_metric_set(
                seam=None,
                dimensions={"Agent": "sample-agent", "ModelProfile": profile},
                metrics=[(metric_name, "Count", value)],
            )
        except Exception as exc:  # noqa: BLE001 — capture the worker failure
            failures.append(exc)

    threads = [
        threading.Thread(target=emit, args=("fast", "ModelInputTokens", 100)),
        threading.Thread(target=emit, args=("reasoning", "ModelCacheReadTokens", 200)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert failures == []
    documents = _emf_documents(capsys.readouterr().out)
    assert len(documents) == 2
    by_profile = {document["ModelProfile"]: document for document in documents}
    assert set(by_profile) == {"fast", "reasoning"}

    fast = by_profile["fast"]
    fast_definition = fast["_aws"]["CloudWatchMetrics"][0]
    assert fast_definition["Namespace"] == "Galaxy"
    assert [metric["Name"] for metric in fast_definition["Metrics"]] == [
        "ModelInputTokens"
    ]
    assert fast["Agent"] == "sample-agent"
    assert fast["ModelInputTokens"] == [100.0]
    assert "ModelCacheReadTokens" not in fast

    reasoning = by_profile["reasoning"]
    reasoning_definition = reasoning["_aws"]["CloudWatchMetrics"][0]
    assert reasoning_definition["Namespace"] == "Galaxy"
    assert [metric["Name"] for metric in reasoning_definition["Metrics"]] == [
        "ModelCacheReadTokens"
    ]
    assert reasoning["Agent"] == "sample-agent"
    assert reasoning["ModelCacheReadTokens"] == [200.0]
    assert "ModelInputTokens" not in reasoning
    assert not any(
        isinstance(warning.message, PowertoolsUserWarning) for warning in recwarn.list
    )


def test_metrics__injected_seam_receives_the_add_flush_clear_sequence() -> None:
    metrics_module = _metrics_module()
    sink = RecordingSink()

    metrics_module.publish_metric_set(
        seam=sink,
        dimensions={"Agent": "sample-agent", "ModelProfile": "fast"},
        metrics=[
            ("ModelInputTokens", "Count", 100),
            ("ModelCacheReadTokens", "Count", 50),
        ],
    )

    assert sink.dimensions == [
        ("Agent", "sample-agent"),
        ("ModelProfile", "fast"),
    ]
    assert [metric[0] for metric in sink.metrics] == [
        "ModelInputTokens",
        "ModelCacheReadTokens",
    ]
    assert sink.emissions[0][3] == {
        "Agent": "sample-agent",
        "ModelProfile": "fast",
    }
    assert sink.flushes == 1
    assert sink.clears == 1


def test_metrics__emission_failure_is_contained_and_always_clears(
    recwarn: pytest.WarningsRecorder,
) -> None:
    metrics_module = _metrics_module()

    class BrokenSink:
        def __init__(self) -> None:
            self.clears = 0

        def add_dimension(self, name: str, value: str) -> None:
            return None

        def add_metric(self, name: str, unit: str, value: float) -> None:
            raise RuntimeError("metric sink unavailable")

        def flush_metrics(self) -> None:
            return None

        def clear_metrics(self) -> None:
            self.clears += 1

    sink = BrokenSink()
    metrics_module.publish_metric_set(
        seam=sink,
        dimensions={"Agent": "sample-agent"},
        metrics=[("ModelInputTokens", "Count", 1)],
    )
    assert sink.clears == 1
    assert not any(
        isinstance(warning.message, PowertoolsUserWarning) for warning in recwarn.list
    )


def test_metrics__all_runtime_call_sites_emit_through_the_shared_emitter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_module = _metrics_module()
    recorded: list[dict[str, Any]] = []

    def recorder(
        *,
        seam: Any = None,
        dimensions: Mapping[str, str] | None = None,
        metrics: Sequence[tuple[str, str, float]] | None = None,
    ) -> None:
        recorded.append(
            {
                "seam": seam,
                "dimensions": dict(dimensions or {}),
                "metrics": list(metrics or []),
            }
        )

    monkeypatch.setattr(metrics_module, "publish_metric_set", recorder)

    # 1. model fallback observability
    model_module._emit_fallback_observability(
        agent="sample-agent",
        correlation_id=CORRELATION,
        primary_profile="reasoning",
        fallback_profile="fast",
        primary_error_category="timeout",
        result="failed",
    )

    # 2. entrypoint cache-usage reporting
    runtime = entrypoint_module.Runtime(
        dependencies=entrypoint_module.RuntimeDependencies(
            tracing_handle=TracingHandle(enabled=False)
        ),
        agent_name="sample-agent",
        allowlist=("listProductSpecification",),
        gateway_url="https://gateway.example/mcp",
    )
    runtime._report_cache_usage(
        CacheUsage(
            input_tokens=2000,
            cache_read_input_tokens=1200,
            cache_creation_input_tokens=0,
            cache_ratio=0.6,
        ),
        profile_name="fast",
        correlation_id=CORRELATION,
    )

    # 3. audit write failure
    class RaisingSink:
        def record(self, item: Mapping[str, Any]) -> None:
            raise RuntimeError("dynamodb unavailable")

    audit.record_executed(
        RaisingSink(),
        audit.AuditRecord(
            correlation_id=CORRELATION,
            agent="sample-agent",
            tool="updateProductSpecification",
            component="product-catalog",
            outcome=audit.OUTCOME_EXECUTED,
            acting_user="u-2",
            confirmation_id="c-1",
            args_hash="h",
            confirmed_at="1970-01-01T00:16:40.000Z",
            idempotency_key="idem-1",
        ),
        now=1000.0,
        ulid=ULID,
    )

    assert len(recorded) == 3
    assert recorded[0]["dimensions"] == {
        "Agent": "sample-agent",
        "PrimaryProfile": "reasoning",
        "FallbackProfile": "fast",
    }
    assert [metric[0] for metric in recorded[0]["metrics"]] == [
        "ModelFallbackUsed",
        "ModelFallbackFailed",
    ]
    assert recorded[1]["dimensions"] == {
        "Agent": "sample-agent",
        "ModelProfile": "fast",
    }
    assert [metric[0] for metric in recorded[1]["metrics"]] == [
        "ModelInputTokens",
        "ModelCacheReadTokens",
    ]
    assert recorded[2]["dimensions"] == {}
    assert [metric[0] for metric in recorded[2]["metrics"]] == ["AgentAuditWriteFailed"]
