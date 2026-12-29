"""The SQS event-source entry — the event-fed projection consumer (design §3
— task 6.2).

The consumer Lambda (``project_management.consumer.handler``) reads the
hub-registered delivery queue (query ``component=product-ordering``) + DLQ
(``maxReceiveCount`` 5) with ``ReportBatchItemFailures`` (batch size 10 — one
bad message must not redeliver the whole batch).

**Message contract** (design §3): ``MessageBody`` = the EventBridge event JSON
whose ``detail`` is exactly the CloudEvents envelope (delivered unchanged by
the hub). The consumer takes ``detail.data.eventId``, ``detail.correlationid``
and ``detail.orderid``; every processing log carries ``correlation_id`` (and
``orderid`` when present).

It **dedupes** on ``detail.data.eventId`` against the platform event-dedupe
table (claim ``project-management#<eventId>``, 7-day TTL) **before any side
effect** — redelivery, a sweeper republish and a DLQ redrive are effect-free
(T9); the claim is **released** on a transient failure before raising, so a
post-fix redrive reprocesses. It then **branches on ``detail.type``**:

- ``galaxy.product-ordering.ProductOrderCreateEvent`` → acceptance →
  :func:`project_management.projection.ensure_project`;
- ``galaxy.product-ordering.ProductOrderStateChangeEvent`` → state change →
  ensure + :func:`project_management.projection.refresh_rollup`;
- ``galaxy.product-ordering.CancelProductOrderStateChangeEvent`` →
  cancellation → refresh (marks the order's items cancelled);
- the orchestration jeopardy signal (D5 — the consumer branches on the pinned
  payload ``{orderId, orderItemId, jeopardy, reason, at}``, not the event
  name): :func:`project_management.projection.apply_jeopardy`; malformed →
  permanent ack (T6);
- any other product-ordering event → dedupe + log (no behavior).

**Auth:** the queue is the authorization boundary — IAM-only ``SendMessage``
from EventBridge via the hub's bus rule; messages carry no caller token, so
the consumer runs **no JWT/Cedar step** (AR-1).

Per-message classification (design §3): **permanent** (malformed envelope, an
order that no longer exists, a malformed jeopardy payload) → logged + acked;
**transient** (product-ordering/party-account 5xx/timeout, DSQL/OCC
exhaustion) → release the claim, report as a batch item failure → SQS
redelivery → DLQ after 5 attempts. Every message emits a structured outcome
log (``outcome=processed|duplicate|rejected-permanent|failed-transient`` +
``order_id`` / ``correlation_id`` / attempt) and an ``ProjectionOutcomes``
metric.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import deps, domain, projection

__all__ = ["CONSUMER_ID", "DEDUPE_TTL_S", "handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()

#: The consumer's identity (the dedupe key prefix).
CONSUMER_ID = "project-management"

#: Dedupe claim TTL: 7 days (the delivered event-hub D5 pattern).
DEDUPE_TTL_S = 7 * 24 * 3600

#: The consumed product-ordering event types (the hub registration query
#: ``component=product-ordering`` delivers them all; the consumer branches).
_PRODUCT_ORDER_CREATE = "galaxy.product-ordering.ProductOrderCreateEvent"
_PRODUCT_ORDER_STATE_CHANGE = "galaxy.product-ordering.ProductOrderStateChangeEvent"
_CANCEL_PRODUCT_ORDER_STATE_CHANGE = (
    "galaxy.product-ordering.CancelProductOrderStateChangeEvent"
)
_PRODUCT_ORDERING_PREFIX = "galaxy.product-ordering."

#: The dedupe table name — resolved at module load and **fail fast** (S-3):
#: the stack always sets it; a missing env is a deployment defect that must
#: surface at cold start, never target a guessed table at runtime.
_DEDUPE_TABLE = (
    os.environ.get("EVENT_DEDUPE_TABLE_NAME")
    or os.environ.get("GALAXY_DEDUPE_TABLE")
    or ""
)
if not _DEDUPE_TABLE:
    raise RuntimeError("EVENT_DEDUPE_TABLE_NAME (or GALAXY_DEDUPE_TABLE) must be set")


def _dedupe_table() -> str:
    # The design §8 key (EVENT_DEDUPE_TABLE_NAME) with the delivered
    # platform key (GALAXY_DEDUPE_TABLE — the event-hub/service-ordering
    # convention) as the fallback.
    return _DEDUPE_TABLE


def _claim_or_skip(event_id: str) -> bool:
    """Conditional PutItem claim; returns False when the event is a duplicate
    (the design §3 dedupe-claim mechanics — the service-ordering pattern).
    The dedupe client is a boto3 DynamoDB **resource** (raw-value item
    surface)."""
    claim_key = f"{CONSUMER_ID}#{event_id}"
    try:
        deps.get_dedupe_client().Table(_dedupe_table()).put_item(
            Item={
                "consumer_event_id": claim_key,
                "expires_at": int(time.time()) + DEDUPE_TTL_S,
            },
            ConditionExpression="attribute_not_exists(consumer_event_id)",
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ConditionalCheckFailedException":
            # Duplicate: the event was already claimed (processed, or being
            # processed) — skip; no double effect (the spec scenario).
            return False
        raise
    return True


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


def _process(record: dict[str, Any]) -> tuple[str, str | None, str]:
    """Run one message; return ``(outcome, order_id, correlation_id)``.

    Raises the underlying exception for the caller to classify (permanent →
    ack; transient → batch item failure → redelivery → DLQ after 5). The
    dedupe claim is written **after** the projection commit (RC-2).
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
    detail = body.get("detail")
    if not isinstance(detail, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="EventBridge event carries no detail envelope",
        )
    data = detail.get("data")
    if not isinstance(data, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Envelope carries no data payload",
        )
    event_id = data.get("eventId")
    if not event_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Envelope carries no eventId",
        )
    event_type = str(detail.get("type", ""))
    orderid = detail.get("orderid")
    correlation_id = str(detail.get("correlationid") or new_correlation_id())

    with use_correlation(correlation_id, str(orderid) if orderid else None):
        if event_type.startswith(_PRODUCT_ORDERING_PREFIX):
            _process_product_ordering_event(event_type, orderid, data.get("event"))
            result_order_id = str(orderid) if orderid else None
        else:
            # Not a product-ordering event: the orchestration jeopardy signal
            # (D5 — the consumer branches on the pinned payload, not the name).
            # Malformed → permanent ack (T6 — no partial write).
            signal = domain.validate_jeopardy_payload(data.get("event"))
            projection.apply_jeopardy(signal)
            result_order_id = signal.order_id

        # RC-2: claim AFTER the commit, not before. A hard kill mid-processing
        # leaves no claim, so the redelivered copy reprocesses — the
        # projection is idempotent find-or-create, so re-applying is safe
        # (T5/T9: no double effect). A failed claim means a completed copy
        # already claimed the event: ack it as a duplicate.
        if not _claim_or_skip(str(event_id)):
            return "duplicate", result_order_id, correlation_id
        return "processed", result_order_id, correlation_id


def _event_order(event_payload: Any) -> dict[str, Any] | None:
    """The ``productOrder`` resource carried on a product-ordering event (the
    create event carries the full accepted resource — including the stamped
    ``orderClassification`` and the project/parent references)."""
    if not isinstance(event_payload, dict):
        return None
    candidate = event_payload.get("productOrder")
    if isinstance(candidate, dict):
        return candidate
    return None


def _process_product_ordering_event(
    event_type: str, orderid: Any, event_payload: Any = None
) -> None:
    """Branch on the product-ordering event family (design §3 table)."""
    if event_type not in (
        _PRODUCT_ORDER_CREATE,
        _PRODUCT_ORDER_STATE_CHANGE,
        _CANCEL_PRODUCT_ORDER_STATE_CHANGE,
    ):
        # Any other product-ordering event: deduped + logged, no behavior.
        _logger.info(
            "product-ordering event received (no behavior)",
            extra={"type": event_type, "orderid": orderid},
        )
        return
    if not isinstance(orderid, str) or not orderid:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Event carries no orderid extension",
        )
    event_order = _event_order(event_payload)
    if event_type == _PRODUCT_ORDER_CREATE:
        # Acceptance → the idempotent find-or-create intake path (Flow 1); the
        # create event carries the order's classification and references.
        projection.ensure_project(orderid, event_order=event_order)
        return
    if event_type == _PRODUCT_ORDER_STATE_CHANGE:
        # State change → ensure (the order may be new) + roll-up (Flow 2).
        projection.ensure_project(orderid, event_order=event_order)
    # CancelProductOrderStateChangeEvent → refresh only (marks the order's
    # items cancelled); a state change also refreshes after the ensure.
    projection.refresh_rollup(orderid)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: process each record; report batch item
    failures for the transient ones (``ReportBatchItemFailures``)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    _metrics.add_dimension("entry", "async")
    failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        event_id: str | None = None
        order_id: str | None = None
        message_correlation = new_correlation_id()
        try:
            # Best-effort pre-extraction of the event id / correlation id for
            # the logs — a malformed body is classified by ``_process`` (a
            # permanent 400), never here.
            try:
                detail = (json.loads(record.get("body", "")) or {}).get("detail")
                if isinstance(detail, dict):
                    data = detail.get("data")
                    if isinstance(data, dict) and data.get("eventId"):
                        event_id = str(data["eventId"])
                    if isinstance(detail.get("correlationid"), str):
                        message_correlation = detail["correlationid"]
            except (json.JSONDecodeError, TypeError, AttributeError, ValueError):
                pass
            outcome, order_id, message_correlation = _process(record)
        except Exception as exc:  # noqa: BLE001 — classify per message
            if domain.is_permanent(exc):
                # Permanent (malformed envelope, unknown order, malformed
                # jeopardy payload): log + ack — retrying cannot help.
                _logger.warning(
                    "message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async",
                        "event_id": event_id,
                        "order_id": order_id,
                        "correlation_id": message_correlation,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("ProjectionOutcomes", "Count", 1)
                continue  # ack — no claim was made (the claim follows success)
            # Transient: report the batch item failure (redelivery → DLQ
            # after 5). No claim was made — the claim follows a successful
            # commit (RC-2) — so there is nothing to release.
            _logger.warning(
                "message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "entry": "async",
                    "event_id": event_id,
                    "order_id": order_id,
                    "correlation_id": message_correlation,
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                },
            )
            _metrics.add_dimension("outcome", "failed-transient")
            _metrics.add_metric("ProjectionOutcomes", "Count", 1)
            if message_id:
                failures.append({"itemIdentifier": message_id})
            continue
        _logger.info(
            "message processed",
            extra={
                "outcome": outcome,
                "entry": "async",
                "event_id": event_id,
                "order_id": order_id,
                "correlation_id": message_correlation,
                "attempt": attempt,
            },
        )
        _metrics.add_dimension("outcome", outcome)
        _metrics.add_metric("ProjectionOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
