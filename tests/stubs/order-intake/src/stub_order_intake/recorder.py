"""The stub async recorder — SQS event-source consumer (design §5.3, §7).

The SQS queue + ``StubRecorderFunction`` (SQS event source) runs the **same**
idempotent handler as the sync endpoint (one handler for both entries, per the
product-ordering baseline): a message whose ``externalId`` was already
submitted synchronously produces no second order, and a new one is recorded
once (spec: "Same order over both channels keeps one identity").

The CPQ simulator sends each async message with ``MessageBody`` = the
ProductOrder JSON and ``MessageAttributes`` = {``externalId``,
``Idempotency-Key``, ``X-Correlation-Id``} (design §5.3).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from stub_order_intake import deps
from stub_order_intake.handler import accept_product_order

__all__ = ["handler"]

_logger = logging.getLogger(__name__)


def _message_attributes(message: dict[str, Any]) -> dict[str, str]:
    """Flatten SQS ``messageAttributes`` to {name: string value}.

    The SQS→Lambda event source delivers each attribute as
    ``{"stringValue": ..., "dataType": ...}`` (lower-case ``stringValue``);
    ``StringValue`` is accepted too for robustness.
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


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: accept each record through the idempotent core.

    A record that fails validation is logged and skipped (the queue's DLQ /
    redrive is the platform's concern, not the stub's); a dedupe hit records
    no second order. Returning normally acks the batch.
    """
    records = event.get("Records", []) if isinstance(event, dict) else []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = record.get("messageId", "")
        try:
            body = json.loads(record.get("body", "{}"))
        except (json.JSONDecodeError, TypeError):
            _logger.warning(
                "skipping a malformed SQS record", extra={"messageId": message_id}
            )
            continue
        attributes = _message_attributes(record)
        idempotency_key = attributes.get("Idempotency-Key")
        correlation_id = attributes.get("X-Correlation-Id", "")
        try:
            result = accept_product_order(
                body, idempotency_key=idempotency_key, correlation_id=correlation_id
            )
        except Exception as exc:  # noqa: BLE001 — a rejected order is logged
            # and skipped; the stub does not retry (the platform's DLQ owns that).
            _logger.warning(
                "stub recorder rejected a record",
                extra={"messageId": message_id, "errorType": type(exc).__name__},
            )
            continue
        _logger.info(
            "stub recorder accepted a record",
            extra={"messageId": message_id, "status": result.status},
        )
    return {"batchItemFailures": []}


def reset() -> None:
    """Drop the store seam (test isolation)."""
    deps.reset()
