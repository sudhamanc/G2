"""Shared EMF metric emission for the sample-agent runtime (F12 / F13).

One emitter for every runtime metric event — ``ModelFallbackUsed``,
``ModelFallbackFailed``, ``ModelInputTokens``, ``ModelCacheReadTokens`` and
``AgentAuditWriteFailed`` (design › Profile resolution to LiteLLM › fallback
observability and › cache-usage surfacing; design › Audit record schema).

**F12 — Powertools class-level state.** Powertools 3.41.0 ``Metrics`` binds
every instance to *class-level* metric, dimension and metadata dicts
(``Metrics().metric_set is Metrics().metric_set`` is ``True``). A module-level
``Metrics`` is therefore one process-wide buffer shared by the three runtime
modules and by any foreign ``Metrics()`` in the process (for example
``galaxy_common``'s handler metrics adding ``HandlerInvocation``): concurrent
requests interleave in that buffer, one request's flush can emit a partially
assembled or foreign-merged set, and one request's ``clear_metrics`` can wipe
another emitter's pending set.

This emitter never relies on that shared buffer. Each event goes through a
fresh ``EphemeralMetrics`` — Powertools' documented non-singleton metrics
object (an alias of ``AmazonCloudWatchEMFProvider``) — whose metric, dimension,
metadata and default-dimension dicts belong to that event alone, and the whole
add -> flush -> clear sequence is serialised under one process-wide lock so
concurrent threads never interleave metrics or their stdout EMF documents. A
foreign ``Metrics()`` buffer is neither read, flushed nor cleared.

**Seam.** ``model``, ``entrypoint`` and ``audit`` keep a module-level
``_metrics`` attribute that tests inject a recording double into; a non-shared
seam object receives the metric calls directly. The production default
(``None``) and any shared Powertools ``Metrics`` wrapper at a seam emit through
the fresh isolated provider instead.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any, Final

from aws_lambda_powertools import Logger, Metrics
from aws_lambda_powertools.metrics import EphemeralMetrics

__all__ = [
    "METRICS_NAMESPACE",
    "METRICS_SERVICE",
    "publish_metric_set",
]

#: CloudWatch EMF namespace and service dimension of every runtime metric set.
METRICS_NAMESPACE: Final[str] = "Galaxy"
METRICS_SERVICE: Final[str] = "sample-agent"

#: One process-wide lock: emits one complete EMF document at a time.
_EMISSION_LOCK = threading.Lock()
_logger = Logger(service=METRICS_SERVICE)


def _emission_target(seam: Any) -> Any:
    """The object that receives this emission's metric calls.

    ``None`` (the production default) and any shared Powertools ``Metrics``
    wrapper installed at a module seam share class-level state across the
    process, so emission goes through a fresh isolated provider instead. Any
    other seam object (a recording double injected by a test) receives the
    calls directly.
    """
    if seam is None or isinstance(seam, Metrics):
        return EphemeralMetrics(
            namespace=METRICS_NAMESPACE,
            service=METRICS_SERVICE,
        )
    return seam


def publish_metric_set(
    *,
    metrics: Sequence[tuple[str, str, float]],
    dimensions: Mapping[str, str] | None = None,
    seam: Any = None,
) -> None:
    """Publish one complete EMF metric set as one CloudWatch EMF document.

    The add-dimensions -> add-metric -> flush -> clear sequence runs under one
    process-wide lock against either a fresh isolated provider (production, or
    a shared ``Metrics`` wrapper at a seam) or the injected recording seam.
    The target's state is cleared in a ``finally``; emission is best-effort
    and never fails the call.
    """
    try:
        with _EMISSION_LOCK:
            target = _emission_target(seam)
            try:
                for name, dimension_value in (dimensions or {}).items():
                    target.add_dimension(name, dimension_value)
                for metric_name, unit, metric_value in metrics:
                    target.add_metric(metric_name, unit, metric_value)
                target.flush_metrics()
            finally:
                target.clear_metrics()
    except Exception as exc:  # noqa: BLE001 — metrics never fail the call
        _logger.warning(
            "metric_emission_failed",
            extra={
                "metric_namespace": METRICS_NAMESPACE,
                "error_type": type(exc).__name__,
            },
        )
