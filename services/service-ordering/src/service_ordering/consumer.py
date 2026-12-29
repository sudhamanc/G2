"""The SQS event-source entry — the async channel (design §6, D2 — task 6.1).

The consumer Lambda (``service_ordering.consumer.handler``) reads the standard
delivery queue + DLQ (``maxReceiveCount`` 5) with ``ReportBatchItemFailures``
(batch size 10 — one bad message must not redeliver the whole batch).

**Message contract** (design §6): ``MessageBody`` = the EventBridge event JSON
whose ``detail`` is exactly the CloudEvents envelope (delivered unchanged by
the hub). The consumer takes ``detail.data.eventId``, ``detail.correlationid``
and ``detail.orderid``; every processing log carries ``correlation_id`` (and
``orderid`` when present).

It **dedupes** on ``eventId`` (the shared ``galaxy-event-dedupe`` table, claim
``service-ordering#<eventId>``, 7-day TTL; ``ConditionalCheckFailed`` →
duplicate → skip; the claim is **released** on a transient failure before
raising, so a post-fix redrive reprocesses) and **branches on
``detail.type``**:

- ``galaxy.product-ordering.ProductOrderCreateEvent`` → resolve the product
  order id (``detail.orderid``, **validated as a UUID at this boundary** —
  TM-SO-02: a non-UUID value is permanent, log + ack), read the order's
  ``orderClassification`` from the event (``data.event.productOrder``) and
  **skip** ``umbrella`` and ``umbrellaRevision`` (no service order, no run, no
  failure report, no event — spec › Umbrella orders and their revisions are
  excluded from decomposition); otherwise run the **same**
  :mod:`service_ordering.decomposition` module as the sync entry (the event is
  a trigger, not a data source — D3);
- ``galaxy.product-ordering.CancelProductOrderCreateEvent`` → cancellation
  propagation (§3.5);
- ``galaxy.product-ordering.ProductOrderStateChangeEvent`` /
  ``CancelProductOrderStateChangeEvent`` → deduped and logged, **no behavior**
  (no spec behavior depends on them in this change).

**Auth:** the queue is the authorization boundary — IAM-only ``SendMessage``
from EventBridge via the hub's bus rule; messages carry no caller token, so
the consumer runs **no JWT/Cedar step** (AR-1).

Per-message classification (design §3.6): permanent (400/404/409-class,
**including a committed business decomposition failure** and the state-gate
no-op) → log + ack; transient (503 dependency/policy/OCC, unexpected) →
release the dedupe claim, report as a batch item failure → SQS redelivery →
DLQ after 5 attempts. Every message emits a structured outcome log and an
``IntakeOutcomes`` metric.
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

from service_ordering import cancellation, decomposition, domain

__all__ = ["CONSUMER_ID", "DEDUPE_TTL_S", "handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()

#: The consumer's identity (the dedupe key prefix).
CONSUMER_ID = "service-ordering"

#: Dedupe claim TTL: 7 days (design › Data model — DynamoDB).
DEDUPE_TTL_S = 7 * 24 * 3600

#: The consumed product-ordering event types (the hub registration query
#: ``component=product-ordering`` delivers them all; the consumer branches).
_PRODUCT_ORDER_CREATE = "galaxy.product-ordering.ProductOrderCreateEvent"
_CANCEL_PRODUCT_ORDER_CREATE = "galaxy.product-ordering.CancelProductOrderCreateEvent"
_PRODUCT_ORDER_STATE_CHANGE = "galaxy.product-ordering.ProductOrderStateChangeEvent"
_CANCEL_PRODUCT_ORDER_STATE_CHANGE = (
    "galaxy.product-ordering.CancelProductOrderStateChangeEvent"
)
_LOGGED_ONLY_TYPES = frozenset(
    {_PRODUCT_ORDER_STATE_CHANGE, _CANCEL_PRODUCT_ORDER_STATE_CHANGE}
)


def _dedupe_table() -> str:
    return os.environ.get("GALAXY_DEDUPE_TABLE", "galaxy-event-dedupe")


def _claim_or_skip(event_id: str, orderid: Any) -> bool:
    """Conditional PutItem claim; returns False when the event is a duplicate
    (the design §6 dedupe-claim mechanics — the demo-consumer pattern). The
    dedupe client is a boto3 DynamoDB **resource** (raw-value item surface)."""
    claim_key = f"{CONSUMER_ID}#{event_id}"
    try:
        deps_dedupe().Table(_dedupe_table()).put_item(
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
            _logger.info(
                "duplicate event skipped (dedupe claim exists)",
                extra={"eventId": event_id, "orderid": orderid},
            )
            return False
        raise
    return True


def _release_claim(event_id: str) -> None:
    """Release the dedupe claim so a post-fix redrive can reprocess (the
    design §6 transient-failure mechanics)."""
    try:
        deps_dedupe().Table(_dedupe_table()).delete_item(
            Key={"consumer_event_id": f"{CONSUMER_ID}#{event_id}"},
        )
    except Exception as exc:  # noqa: BLE001 — releasing is best-effort
        _logger.warning(
            "dedupe claim release failed",
            extra={"eventId": event_id, "error_type": type(exc).__name__},
        )


def deps_dedupe() -> Any:
    """The DynamoDB client for the dedupe table (the deps seam)."""
    from service_ordering import deps

    return deps.get_dedupe_client()


def _event_order_classification(data: dict[str, Any]) -> str | None:
    """The ``orderClassification`` carried on the ProductOrderCreateEvent's
    accepted ``ProductOrder`` resource (``data.event.productOrder``), or None
    when absent (the delivered pre-hierarchy payload)."""
    event = data.get("event")
    if not isinstance(event, dict):
        return None
    product_order = event.get("productOrder")
    if not isinstance(product_order, dict):
        return None
    classification = product_order.get("orderClassification")
    return classification if isinstance(classification, str) else None


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


def _process(record: dict[str, Any]) -> tuple[str, str | None, str]:
    """Run one message; return ``(outcome, order_id, correlation_id)``.

    Raises the underlying exception for the caller to classify (permanent →
    ack, transient → release claim + batch item failure).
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
        # Dedupe claim (the design §6 mechanics): a duplicate is skipped.
        if not _claim_or_skip(str(event_id), orderid):
            return "duplicate", (str(orderid) if orderid else None), correlation_id

        if event_type in _LOGGED_ONLY_TYPES:
            # Received, no behavior (HLD Events table — no spec behavior
            # depends on them in this change; available for audit).
            _logger.info(
                "product-ordering state-change event received (no behavior)",
                extra={
                    "eventId": str(event_id),
                    "type": event_type,
                    "orderid": orderid,
                },
            )
            return "logged", (str(orderid) if orderid else None), correlation_id

        if event_type not in (_PRODUCT_ORDER_CREATE, _CANCEL_PRODUCT_ORDER_CREATE):
            # An event type this consumer does not act on — deduped + logged.
            _logger.info(
                "event type not acted on (deduped + logged)",
                extra={"eventId": str(event_id), "type": event_type},
            )
            return "ignored", (str(orderid) if orderid else None), correlation_id

        # TM-SO-02: the orderid extension is validated as a UUID at this
        # boundary — a non-UUID value is permanent (log + ack, no redelivery;
        # the message can never become valid by redelivery).
        if not isinstance(orderid, str) or not orderid:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="Event carries no orderid extension",
            )
        product_order_id = domain.canonical_product_order_id(orderid)
        if product_order_id is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="orderid must be a UUID",
            )

        if event_type == _PRODUCT_ORDER_CREATE:
            # Umbrella exclusion (spec › Umbrella orders and their revisions
            # are excluded from decomposition; design › Handlers and modules ›
            # service-ordering): the orderClassification rides the
            # ProductOrderCreateEvent. An umbrella order or a revision of one
            # is skipped — no service order, no run, no failure report, no
            # event. A missing classification is a delivered order (decompose).
            order_classification = _event_order_classification(data)
            if decomposition.is_decomposition_excluded(order_classification):
                _logger.info(
                    "decomposition skipped: umbrella orders and their revisions "
                    "are excluded from decomposition",
                    extra={
                        "outcome": "excluded",
                        "eventId": str(event_id),
                        "type": event_type,
                        "orderid": orderid,
                        "order_classification": order_classification,
                    },
                )
                return "excluded", product_order_id, correlation_id
            result = decomposition.decompose_async(
                product_order_id, correlation_id=correlation_id
            )
            return result.outcome, product_order_id, correlation_id

        # CancelProductOrderCreateEvent → cancellation propagation (§3.5).
        cancellation.propagate_cancellation(
            product_order_id, correlation_id=correlation_id
        )
        return "cancelled-propagated", product_order_id, correlation_id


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
                # Permanent (incl. a committed business decomposition failure
                # and a non-UUID orderid): log + ack — retrying cannot help.
                _logger.warning(
                    "message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async",
                        "event_id": event_id,
                        "correlation_id": message_correlation,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("IntakeOutcomes", "Count", 1)
                continue  # ack — keep the claim
            # Transient: release the dedupe claim so a post-fix redrive
            # reprocesses, then report the batch item failure.
            if event_id is not None:
                _release_claim(event_id)
            _logger.warning(
                "message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "entry": "async",
                    "event_id": event_id,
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
        _metrics.add_metric("IntakeOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
