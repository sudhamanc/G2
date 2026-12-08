"""The SQS event-source entry — the async instruction-intake channel (design
§6, D2 — task 6.1).

The consumer Lambda (``billing_bridge.consumer.handler``) reads the standard
intake queue + DLQ (``maxReceiveCount`` 5) with ``ReportBatchItemFailures``
(batch size 10 — one bad message must not redeliver the whole batch).

**Message contract** (design §6): ``MessageBody`` = the ``BillingInstructionCreate``
JSON; ``MessageAttributes`` = ``Idempotency-Key`` (**required** — absent →
permanent 400-class rejection, logged + acked), ``X-Correlation-Id`` (via
``resolve_correlation_id``).

It runs the **same** :mod:`billing_bridge.accept` module as the sync entry —
no idempotency gateway (the ``UNIQUE(idempotency_key)`` guard is the complete
redelivery guard) and **no JWT/Cedar step** (the queue policy is the
authorization boundary — threat-model 10; the queue accepts ``SendMessage``
only from the submitter's execution role).

Per-message classification (design §6): permanent (400/404/409-class) →
log + ack; transient (503 policy/OCC, unexpected) → reported as a batch item
failure → SQS redelivery → DLQ after 5 attempts. Every message emits a
structured outcome log (``outcome=accepted|duplicate-key|not-billable|
rejected-permanent|failed-transient`` + ``instruction_id``/``idempotency_key``/
``correlation_id``/attempt) and an ``IntakeOutcomes`` metric. The inline
dispatch runs here too (same handler); its outcome never affects the ack.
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

from billing_bridge import accept, domain

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()


def _flatten_attributes(message: dict[str, Any]) -> dict[str, str]:
    """Flatten SQS ``messageAttributes`` to {name: string value}.

    The SQS→Lambda event source delivers each attribute as
    ``{"stringValue": ..., "dataType": ...}`` (lower-case ``stringValue``);
    ``StringValue`` is accepted too for robustness (the delivered
    product-ordering pattern).
    """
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


def _message_correlation_id(record: dict[str, Any]) -> str:
    attributes = _flatten_attributes(record)
    return (
        resolve_correlation_id(
            {"x-correlation-id": attributes.get("X-Correlation-Id") or ""}
        )
        or new_correlation_id()
    )


def _process(record: dict[str, Any]) -> tuple[str, str | None, str]:
    """Run one message through the shared accept module; return
    ``(outcome, instruction_id, correlation_id)``.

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
        # The Idempotency-Key attribute is required and authoritative (§6):
        # absent → permanent 400-class; the UNIQUE(idempotency_key) guard is
        # the complete redelivery guard (no gateway on this path).
        idempotency_key = attributes.get("Idempotency-Key")
        if not idempotency_key:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="MissingIdempotencyKey",
                message="Idempotency-Key message attribute is required",
            )
        result = accept.accept_async(
            body,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
    return result.outcome, result.instruction_id, correlation_id


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: accept each record; report batch item
    failures for the transient ones (``ReportBatchItemFailures``)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    _metrics.add_dimension("entry", "async")
    failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        idempotency_key: str | None = None
        message_correlation = _message_correlation_id(record)
        try:
            idempotency_key = _flatten_attributes(record).get("Idempotency-Key")
            outcome, instruction_id, message_correlation = _process(record)
        except Exception as exc:  # noqa: BLE001 — classify per message
            if domain.is_permanent(exc):
                _logger.warning(
                    "intake message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async",
                        "idempotency_key": idempotency_key,
                        "correlation_id": message_correlation,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("IntakeOutcomes", "Count", 1)
                continue  # ack — retrying cannot help
            _logger.warning(
                "intake message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "entry": "async",
                    "idempotency_key": idempotency_key,
                    "correlation_id": message_correlation,
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                },
            )
            _metrics.add_dimension("outcome", "failed-transient")
            _metrics.add_metric("IntakeOutcomes", "Count", 1)
            if message_id:
                failures.append({"itemIdentifier": message_id})
            continue
        _logger.info(
            "intake message processed",
            extra={
                "outcome": outcome,
                "entry": "async",
                "instruction_id": instruction_id,
                "idempotency_key": idempotency_key,
                "correlation_id": message_correlation,
                "attempt": attempt,
            },
        )
        _metrics.add_dimension("outcome", outcome)
        _metrics.add_metric("IntakeOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
