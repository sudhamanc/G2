"""The SQS event-source entry — the async adoption-intake channel
(add-installed-base-read-and-adopt — design D8, task 4.3).

The adoption consumer Lambda (``inventory_sync.adoption_consumer.handler``)
reads the dedicated ``galaxy-dev-inventory-adoption-intake`` queue + DLQ
(``maxReceiveCount`` 5) with ``ReportBatchItemFailures`` (batch size 10 — one
bad message must not redeliver the whole batch).

**Message contract** (design › Adoption lifecycle): ``MessageBody`` = the
``AdoptionBatchCreate`` JSON; ``MessageAttributes`` = ``Idempotency-Key``
(**required** — absent → permanent 400-class rejection, logged + acked),
``X-Correlation-Id`` (via ``resolve_correlation_id``).

It runs the **same** :mod:`inventory_sync.adoption` accept module as the sync
entry — no idempotency gateway (the ``UNIQUE(idempotency_key)`` guard is the
complete cross-entry guard) and **no JWT/Cedar step** (the queue policy is the
authorization boundary — AR-1/TM-9; the queue accepts ``SendMessage`` only
from the submitters' execution roles). The consumer env drops only the
JWT/Cedar/idempotency/callback-secret vars (the delivered TM-IS-04 pattern) —
the consumer cannot reach those paths.

Per-message classification (the delivered error layering): permanent
(400/404/409-class) → log + ack; transient (503 policy/OCC, unexpected) →
reported as a batch item failure → SQS redelivery → DLQ after 5 attempts.
"""

from __future__ import annotations

import json
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.observability import (
    new_correlation_id,
    resolve_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from inventory_sync import adoption, domain

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()


def _flatten_attributes(message: dict[str, Any]) -> dict[str, str]:
    """Flatten SQS ``messageAttributes`` to {name: string value} (the
    delivered consumer pattern)."""
    raw = message.get("messageAttributes") or {}
    flattened: dict[str, str] = {}
    for name, attr in raw.items():
        if not isinstance(attr, dict):
            continue
        value = attr.get("stringValue", attr.get("StringValue"))
        if value is not None:
            flattened[str(name)] = str(value)
    return flattened


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


def _process(record: dict[str, Any]) -> tuple[str, str, str]:
    """Run one message through the shared adoption accept module; return
    ``(outcome, batch_id, correlation_id)``.

    Raises the underlying exception for the caller to classify (permanent →
    ack, transient → batch item failure).
    """
    try:
        body: Any = json.loads(record.get("body", ""))
    except (json.JSONDecodeError, TypeError):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Message body is not valid JSON",
        ) from None
    if not isinstance(body, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Message body must be a JSON object",
        )

    attributes = _flatten_attributes(record)
    correlation_id = (
        resolve_correlation_id(
            {"x-correlation-id": attributes.get("X-Correlation-Id") or ""}
        )
        or new_correlation_id()
    )
    with use_correlation(correlation_id):
        # The Idempotency-Key attribute is required and authoritative: absent
        # → permanent 400-class; the UNIQUE(idempotency_key) guard is the
        # complete redelivery guard (no gateway on this path).
        idempotency_key = attributes.get("Idempotency-Key")
        if not idempotency_key:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="MissingIdempotencyKey",
                message="Idempotency-Key message attribute is required",
            )
        result = adoption.accept_adoption_async(
            body,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
    return result.outcome, result.batch_id, correlation_id


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: accept each record; report batch item
    failures for the transient ones (``ReportBatchItemFailures``)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    _metrics.add_dimension("entry", "adoption-async")
    failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        idempotency_key: str | None = None
        message_correlation = _process_correlation(record)
        try:
            idempotency_key = _flatten_attributes(record).get("Idempotency-Key")
            outcome, batch_id, message_correlation = _process(record)
        except Exception as exc:  # noqa: BLE001 — classify per message
            if domain.is_permanent(exc):
                _logger.warning(
                    "adoption intake message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "adoption-async",
                        "idempotency_key": idempotency_key,
                        "correlation_id": message_correlation,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("AdoptionIntakeOutcomes", "Count", 1)
                continue  # ack — retrying cannot help
            _logger.warning(
                "adoption intake message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "entry": "adoption-async",
                    "idempotency_key": idempotency_key,
                    "correlation_id": message_correlation,
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                },
            )
            _metrics.add_dimension("outcome", "failed-transient")
            _metrics.add_metric("AdoptionIntakeOutcomes", "Count", 1)
            if message_id:
                failures.append({"itemIdentifier": message_id})
            continue
        _logger.info(
            "adoption intake message processed",
            extra={
                "outcome": outcome,
                "entry": "adoption-async",
                "batch_id": batch_id,
                "idempotency_key": idempotency_key,
                "correlation_id": message_correlation,
                "attempt": attempt,
            },
        )
        _metrics.add_dimension("outcome", outcome)
        _metrics.add_metric("AdoptionIntakeOutcomes", "Count", 1)
    return {"batchItemFailures": failures}


def _process_correlation(record: dict[str, Any]) -> str:
    attributes = _flatten_attributes(record)
    return (
        resolve_correlation_id(
            {"x-correlation-id": attributes.get("X-Correlation-Id") or ""}
        )
        or new_correlation_id()
    )
