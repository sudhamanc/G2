"""The SQS event-source entry — the event-fed projection consumer (design §3
— task 6.2; add-four-date-model task 4.5).

The consumer Lambda (``project_management.consumer.handler``) reads two
hub-registered delivery queues + DLQs (``maxReceiveCount`` 5) with
``ReportBatchItemFailures`` (batch size 10 — one bad message must not
redeliver the whole batch):

- the existing ``galaxy-eventhub-project-management`` queue (registration
  ``component=product-ordering``);
- the new ``galaxy-eventhub-project-management-orch`` queue (registration
  ``component=orchestration``; add-four-date-model, design › Workflows).

**Message contract** (design §3): ``MessageBody`` = the EventBridge event JSON
whose ``detail`` is exactly the CloudEvents envelope (delivered unchanged by
the hub). The consumer takes ``detail.data.eventId``, ``detail.correlationid``
and ``detail.orderid``; every processing log carries ``correlation_id`` (and
``orderid`` when present). The **consuming queue's component** (from the SQS
record's ``eventSourceARN``) selects the branch first — advisory A-4: an
unknown or missing queue fails closed as a permanent ack.

It **dedupes** on ``detail.data.eventId`` against the platform event-dedupe
table (claim ``project-management#<eventId>``, 7-day TTL) **after the commit
(RC-2)** — redelivery, a sweeper republish and a DLQ redrive are effect-free
(T9); a transient failure makes no claim, so a post-fix redrive reprocesses.
It then **branches on the consuming queue's component and ``detail.type``**:

- **product-ordering queue** (``component=product-ordering``):
  - ``galaxy.product-ordering.ProductOrderCreateEvent`` → acceptance →
    :func:`project_management.projection.ensure_project`;
  - ``galaxy.product-ordering.ProductOrderStateChangeEvent`` → state change
    → ensure + :func:`project_management.projection.refresh_rollup`;
  - ``galaxy.product-ordering.CancelProductOrderStateChangeEvent`` →
    cancellation → refresh (marks the order's items cancelled);
  - ``galaxy.product-ordering.ProductOrderAttributeValueChangeEvent`` →
    committed/requested date refresh →
    :func:`project_management.projection.refresh_order_dates`
    (add-four-date-model);
  - any other product-ordering event → dedupe + log (no behavior);
  - a ``galaxy.orchestration.*`` type on this queue is the wrong
    registration → permanent ack, no write, no event;
  - the legacy non-prefixed jeopardy signal (fallback ``else``, inert on the
    bus) → :func:`project_management.projection.apply_jeopardy`; malformed →
    permanent ack (T6).
- **orchestration queue** (``component=orchestration``): validate
  ``detail.source == "urn:galaxy:orchestration"`` and a known type set
  (threat-model C-4; unknown/malformed → permanent ack, no write, no event);
  map by the ``(orderid, productOrderItemId)`` pair only (C-5: an order not
  linked yet is transient; an unknown item is permanent):
  - ``PlanItemDateChangeEvent`` → record ``actual_date = max(existing,
    payload.actualDate)`` when present and recompute;
  - ``PlanItemStateChangeEvent`` with a final state (``completed``,
    ``cancelled``, ``skipped``, ``compensated``) → recompute from committed
    state (a cancelled plan item never cancels the order);
  - ``PlanItemAtRiskRaised/ClearedEvent``, ``PlanJeopardyRaised/ClearedEvent``
    and ``PlanItemFalloutEvent`` → set/clear the item jeopardy
    (``jeopardyReason`` normalized through
    ``domain._normalize_jeopardy_reason`` — ≤ 500, control characters
    stripped, never stored verbatim — C-6) and recompute;
  - ``OrchestrationPlanStateChangeEvent(cancelled)`` →
    :func:`project_management.projection.refresh_rollup`.

**Auth:** the queue is the authorization boundary — IAM-only ``SendMessage``
from EventBridge via the hub's bus rule; messages carry no caller token, so
the consumer runs **no JWT/Cedar step** (AR-1).

Per-message classification: **permanent** (malformed envelope, unknown
queue/type/source, an order item that does not exist, a malformed payload) →
logged + acked; **transient** (product-ordering/party-account 5xx/timeout,
DSQL/OCC exhaustion, a product order not linked to a project yet → RC-3) →
report as a batch item failure → SQS redelivery → DLQ after 5 attempts. Every
message emits a structured outcome log
(``outcome=processed|duplicate|rejected-permanent|failed-transient`` +
``order_id`` / ``correlation_id`` / attempt) and a ``ProjectionOutcomes``
metric.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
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
#: add-four-date-model (task 4.5): the order's committed/requested date
#: change trigger (the event is a trigger; the projection reads the current
#: order — ADR-0015).
_PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE = (
    "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
)
_PRODUCT_ORDERING_PREFIX = "galaxy.product-ordering."

#: The orchestration consumer branch (add-four-date-model, task 4.5): the new
#: ``component=orchestration`` registration delivers these eight types on the
#: ``galaxy-eventhub-project-management-orch`` queue
#: (contracts/asyncapi/project-management.yaml › orchestrationPlanItemEvents).
_ORCHESTRATION_PREFIX = "galaxy.orchestration."
_ORCHESTRATION_SOURCE = "urn:galaxy:orchestration"
_PLAN_ITEM_DATE_CHANGE = "galaxy.orchestration.PlanItemDateChangeEvent"
_PLAN_ITEM_STATE_CHANGE = "galaxy.orchestration.PlanItemStateChangeEvent"
_PLAN_ITEM_AT_RISK_RAISED = "galaxy.orchestration.PlanItemAtRiskRaisedEvent"
_PLAN_ITEM_AT_RISK_CLEARED = "galaxy.orchestration.PlanItemAtRiskClearedEvent"
_PLAN_ITEM_FALLOUT = "galaxy.orchestration.PlanItemFalloutEvent"
_PLAN_JEOPARDY_RAISED = "galaxy.orchestration.PlanJeopardyRaisedEvent"
_PLAN_JEOPARDY_CLEARED = "galaxy.orchestration.PlanJeopardyClearedEvent"
_ORCHESTRATION_PLAN_STATE_CHANGE = (
    "galaxy.orchestration.OrchestrationPlanStateChangeEvent"
)
_ORCHESTRATION_KNOWN_TYPES: frozenset[str] = frozenset(
    {
        _PLAN_ITEM_DATE_CHANGE,
        _PLAN_ITEM_STATE_CHANGE,
        _PLAN_ITEM_AT_RISK_RAISED,
        _PLAN_ITEM_AT_RISK_CLEARED,
        _PLAN_ITEM_FALLOUT,
        _PLAN_JEOPARDY_RAISED,
        _PLAN_JEOPARDY_CLEARED,
        _ORCHESTRATION_PLAN_STATE_CHANGE,
    }
)

#: The final plan-item states that trigger a recomputation from committed
#: state (a cancelled plan item does not cancel the order — design ›
#: Workflows).
_PLAN_ITEM_RECOMPUTE_STATES: frozenset[str] = frozenset(
    {"completed", "cancelled", "skipped", "compensated"}
)

#: The consuming queue → its registration's component (advisory A-4): the hub
#: derives the delivery-queue name from the registration callback
#: (``galaxy-eventhub-<consumerId>``), so each queue is fed by exactly one
#: component. An unknown queue fails closed (permanent ack).
_QUEUE_COMPONENTS: dict[str, str] = {
    "galaxy-eventhub-project-management": "product-ordering",
    "galaxy-eventhub-project-management-orch": "orchestration",
}


def _queue_component(record: dict[str, Any]) -> str | None:
    """The component of the consuming queue a record arrived on (advisory A-4).
    The queue name comes from the SQS ``eventSourceARN``; ``None`` for a
    missing/unknown queue (fail closed — permanent ack)."""
    arn = record.get("eventSourceARN")
    if not isinstance(arn, str) or not arn:
        return None
    return _QUEUE_COMPONENTS.get(arn.rsplit(":", 1)[-1])


def _permanent(message: str) -> TmfApiError:
    """A permanent (400-class) rejection — logged + acked, never retried."""
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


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
        raise _permanent("Message body is not valid JSON") from None
    if not isinstance(body, dict):
        raise _permanent("Message body must be a JSON object")
    detail = body.get("detail")
    if not isinstance(detail, dict):
        raise _permanent("EventBridge event carries no detail envelope")
    data = detail.get("data")
    if not isinstance(data, dict):
        raise _permanent("Envelope carries no data payload")
    event_id = data.get("eventId")
    if not event_id:
        raise _permanent("Envelope carries no eventId")
    # Advisory A-4: the branch is selected by the consuming queue's component.
    # The two delivery queues are fed by one registration each; a missing or
    # unknown queue fails closed (permanent ack, no write, no event).
    queue_component = _queue_component(record)
    if queue_component is None:
        raise _permanent("Message arrived on an unknown delivery queue")
    event_type = str(detail.get("type", ""))
    orderid = detail.get("orderid")
    correlation_id = str(detail.get("correlationid") or new_correlation_id())
    result_order_id: str | None
    with use_correlation(correlation_id, str(orderid) if orderid else None):
        if queue_component == "orchestration":
            result_order_id = _process_orchestration_event(
                event_type, detail.get("source"), orderid, data.get("event")
            )
        elif event_type.startswith(_PRODUCT_ORDERING_PREFIX):
            _process_product_ordering_event(event_type, orderid, data.get("event"))
            result_order_id = str(orderid) if orderid else None
        elif event_type.startswith(_ORCHESTRATION_PREFIX):
            # A galaxy.orchestration.* event on the product-ordering queue is
            # the wrong registration: permanent ack, no write, no event — it
            # never falls through to the legacy jeopardy branch.
            raise _permanent(
                "orchestration event received on the product-ordering queue"
            )
        else:
            # The legacy non-prefixed orchestration jeopardy signal (D5 — the
            # consumer branches on the pinned payload, not the name); inert on
            # the bus, kept as the fallback `else`. Malformed → permanent ack
            # (T6 — no partial write).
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
        _PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE,
    ):
        # Any other product-ordering event: deduped + logged, no behavior.
        _logger.info(
            "product-ordering event received (no behavior)",
            extra={"type": event_type, "orderid": orderid},
        )
        return
    if not isinstance(orderid, str) or not orderid:
        raise _permanent("Event carries no orderid extension")
    if event_type == _PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE:
        # add-four-date-model (task 4.5): committed/requested date refresh
        # from the CURRENT order read, then recompute (transitions only).
        projection.refresh_order_dates(orderid)
        return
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


# --------------------------------------------------------------------------
# The orchestration consumer branch (add-four-date-model, task 4.5)
# --------------------------------------------------------------------------


def _require_dict(value: Any, message: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _permanent(message)
    return value


def _parse_optional_instant(value: Any) -> datetime | None:
    """Parse the payload's ``actualDate`` (ISO-8601, tz-aware). ``None`` when
    absent; a malformed or naive/bare value is a permanent ack."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise _permanent("planItem.actualDate must be an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _permanent(
            "planItem.actualDate is not a valid ISO-8601 timestamp"
        ) from None
    if parsed.tzinfo is None:
        raise _permanent("planItem.actualDate requires a timezone offset")
    return parsed.astimezone(UTC)


def _normalize_reason(value: Any) -> str | None:
    """Normalize an event's reason through the delivered cap/strip helper
    (threat-model C-6: <= 500 chars, control characters stripped, never
    stored verbatim)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _permanent("event reason must be a string")
    return domain._normalize_jeopardy_reason(value)


def _set_item_jeopardy(
    order_id: str,
    order_item_id: str,
    *,
    jeopardy: bool,
    reason: str | None,
) -> None:
    """Set or clear the item's jeopardy and the milestone roll-up through the
    delivered projection seam, then recompute derived status from committed
    state (writes and announces transitions only)."""
    projection.apply_jeopardy(
        domain.JeopardySignal(
            order_id=order_id,
            order_item_id=order_item_id,
            jeopardy=jeopardy,
            reason=reason,
            at=None,
        )
    )
    projection.record_actual_date(order_id, order_item_id, None)


def _process_orchestration_event(
    event_type: str, source: Any, orderid: Any, event: Any
) -> str:
    """Handle one message from the ``component=orchestration`` queue.

    Validates the envelope source (``urn:galaxy:orchestration``) and the known
    type set (threat-model C-4), maps by the ``(orderid, productOrderItemId)``
    pair only (C-5) and applies the branch. Every malformed, unknown or
    mismatched message is a permanent ack (no write, no event, no claim).
    Returns the order id for the outcome log.
    """
    if source != _ORCHESTRATION_SOURCE:
        raise _permanent("orchestration event source must be urn:galaxy:orchestration")
    if event_type not in _ORCHESTRATION_KNOWN_TYPES:
        raise _permanent(f"unknown orchestration event type {event_type!r}")
    if not isinstance(orderid, str) or not orderid:
        raise _permanent("Event carries no orderid extension")
    if not isinstance(event, dict):
        raise _permanent("orchestration envelope carries no event payload")

    if event_type == _ORCHESTRATION_PLAN_STATE_CHANGE:
        plan = _require_dict(
            event.get("orchestrationPlan"),
            "OrchestrationPlanStateChangeEvent requires orchestrationPlan",
        )
        state = plan.get("state")
        if not isinstance(state, str) or not state:
            raise _permanent("orchestrationPlan.state must be a string")
        if state == "cancelled":
            # Plan-level cancellation: items cancelled, one announcement per
            # affected site/milestone, then never again (SV-ADV-2).
            projection.refresh_rollup(orderid)
        else:
            _logger.info(
                "orchestration plan state change (no behavior)",
                extra={"type": event_type, "state": state, "orderid": orderid},
            )
        return orderid

    plan_item = _require_dict(
        event.get("planItem"), f"{event_type} requires a planItem payload"
    )
    product_order_item_id = plan_item.get("productOrderItemId")
    if not isinstance(product_order_item_id, str) or not product_order_item_id:
        raise _permanent("planItem.productOrderItemId is required")

    if event_type == _PLAN_ITEM_DATE_CHANGE:
        # actual_date = max(existing, payload.actualDate) when present, then
        # recompute (record_actual_date is the monotonic diff seam).
        actual_date = _parse_optional_instant(plan_item.get("actualDate"))
        projection.record_actual_date(orderid, product_order_item_id, actual_date)
        return orderid

    if event_type == _PLAN_ITEM_STATE_CHANGE:
        state = plan_item.get("state")
        if not isinstance(state, str) or not state:
            raise _permanent("planItem.state must be a string")
        if state in _PLAN_ITEM_RECOMPUTE_STATES:
            # Recompute from the committed projection state — the payload
            # never records an actual date and a cancelled plan item does not
            # cancel the order.
            projection.record_actual_date(orderid, product_order_item_id, None)
        else:
            _logger.info(
                "plan-item state change (no behavior)",
                extra={"type": event_type, "state": state, "orderid": orderid},
            )
        return orderid

    if event_type == _PLAN_ITEM_FALLOUT:
        if plan_item.get("state") != "fallout":
            raise _permanent("PlanItemFalloutEvent requires planItem.state 'fallout'")
        fallout_task = _require_dict(
            event.get("falloutTask"), "PlanItemFalloutEvent requires falloutTask"
        )
        reason = _normalize_reason(fallout_task.get("failureReason"))
        _set_item_jeopardy(orderid, product_order_item_id, jeopardy=True, reason=reason)
        return orderid

    # PlanItemAtRiskRaised/ClearedEvent and PlanJeopardyRaised/ClearedEvent:
    # the event type names the transition; the payload flag must agree.
    raised = event_type in (_PLAN_ITEM_AT_RISK_RAISED, _PLAN_JEOPARDY_RAISED)
    flag_field = (
        "jeopardy"
        if event_type in (_PLAN_JEOPARDY_RAISED, _PLAN_JEOPARDY_CLEARED)
        else "atRisk"
    )
    flagged = plan_item.get(flag_field)
    if not isinstance(flagged, bool) or flagged is not raised:
        raise _permanent(
            f"{event_type} requires planItem.{flag_field} to be {str(raised).lower()}"
        )
    reason = _normalize_reason(plan_item.get("reason")) if raised else None
    _set_item_jeopardy(orderid, product_order_item_id, jeopardy=raised, reason=reason)
    return orderid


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
