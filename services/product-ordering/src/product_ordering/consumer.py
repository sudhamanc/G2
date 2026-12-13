"""The SQS event-source entry — the async order-intake channel (design §6,
D2 — task 6.1).

The consumer Lambda (``product_ordering.consumer.handler``) reads the standard
intake queue + DLQ (``maxReceiveCount`` 5) with ``ReportBatchItemFailures``
(batch size 10 — one bad message must not redeliver the whole batch).

**Message contract** (exactly what the delivered CPQ simulator sends):
``MessageBody`` = the ``ProductOrder`` JSON; ``MessageAttributes`` =
``externalId`` (**required** — TM-PO-02), ``Idempotency-Key``,
``X-Correlation-Id``. A malformed body, a **missing ``externalId``
attribute**, or an attribute/body ``externalId`` **mismatch** is a permanent
400-class rejection (logged + acked — retrying cannot help).

It runs the **same** :mod:`product_ordering.accept` module as the sync entry —
no idempotency gateway (the ``UNIQUE(external_id)`` guard is the complete
redelivery guard, and the required attribute makes it universal) and **no
JWT/Cedar step** (the queue policy is the authorization boundary — AR-1; the
queue accepts ``SendMessage`` only from the CPQ simulator's execution role).

Per-message classification (design §3.5): permanent (400/404/409-class) →
log + ack; transient (503 catalog/OCC, unexpected) → reported as a batch item
failure → SQS redelivery → DLQ after 5 attempts. Every message emits a
structured outcome log (``outcome=accepted|duplicate-natural-key|
rejected-permanent|failed-transient`` + ``order_id``/``external_id``/
``correlation_id``/attempt) and an ``IntakeOutcomes`` metric.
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

from product_ordering import accept, domain

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()


def _flatten_attributes(message: dict[str, Any]) -> dict[str, str]:
    """Flatten SQS ``messageAttributes`` to {name: string value}.

    The SQS→Lambda event source delivers each attribute as
    ``{"stringValue": ..., "dataType": ...}`` (lower-case ``stringValue``);
    ``StringValue`` is accepted too for robustness (the delivered stub's
    pattern).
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


def _process(record: dict[str, Any]) -> tuple[str, str, str]:
    """Run one message through the shared accept module; return
    ``(outcome, order_id, correlation_id)``.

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
        # The externalId attribute is required and authoritative (TM-PO-02):
        # absent → permanent 400-class; mismatch → 400.
        body_external_id = domain.extract_external_id(body.get("externalId"))
        external_id = domain.require_external_id_attribute(
            attributes.get("externalId"), body_external_id
        )
        result = accept.accept_async(
            body, external_id_attribute=external_id, correlation_id=correlation_id
        )
    return result.outcome, result.order_id, correlation_id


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
        external_id: str | None = None
        message_correlation = (
            resolve_correlation_id(
                {
                    "x-correlation-id": _flatten_attributes(record).get(
                        "X-Correlation-Id"
                    )
                    or ""
                }
            )
            or new_correlation_id()
        )
        try:
            attributes = _flatten_attributes(record)
            external_id = attributes.get("externalId")
            outcome, order_id, message_correlation = _process(record)
        except Exception as exc:  # noqa: BLE001 — classify per message
            if domain.is_permanent(exc):
                _logger.warning(
                    "intake message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async",
                        "external_id": external_id,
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
                    "external_id": external_id,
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
        if outcome == "routing-rejected":
            # D11: a routing rejection is a permanent 400-class result — the
            # async entry logs it and acks (never redelivered; redelivery
            # would re-evaluate deterministically under the UNIQUE guard).
            _logger.warning(
                "intake message rejected permanently (routing; logged + acked)",
                extra={
                    "outcome": "routing-rejected",
                    "entry": "async",
                    "external_id": external_id,
                    "correlation_id": message_correlation,
                    "attempt": attempt,
                    "reason": "IntakeRoutingRejected",
                },
            )
            _metrics.add_dimension("outcome", "routing-rejected")
            _metrics.add_metric("IntakeOutcomes", "Count", 1)
            continue  # ack — retrying cannot help
        _logger.info(
            "intake message processed",
            extra={
                "outcome": outcome,
                "entry": "async",
                "order_id": order_id,
                "external_id": external_id,
                "correlation_id": message_correlation,
                "attempt": attempt,
            },
        )
        _metrics.add_dimension("outcome", outcome)
        _metrics.add_metric("IntakeOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
