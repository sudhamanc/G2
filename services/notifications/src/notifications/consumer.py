"""The event consumer (task 5.1) — the SQS event-source entry implementing
design › Workflows 1, **steps in the pinned order (the TM-2 ordering is
load-bearing)**:

1. ``parse-envelope`` — invalid envelope → **permanent reject** (log + ack,
   never retried). **TM-7 component-prefix check:** the event's component
   must match the component-scoped queue it arrived on (``notifications-po``
   ↔ ``galaxy.product-ordering.*``, ``-orch`` ↔ ``galaxy.orchestration.*``,
   ``-pm`` ↔ ``galaxy.project-management.*``; mismatch → permanent reject,
   logged + acked, never processed). ``galaxy.eventhub.canary.*`` → silent
   ack.
2. ``dedup-check`` — **read** the DynamoDB marker (present → ack, no effect;
   before the ack, any email rows a crashed previous invocation stranded at
   ``pending`` for this source are re-sent — RC-N2 recovery).
3. ``load-rules`` (enabled, per batch — D8). ``ProjectTaskStateChangeEvent``
   takes the **freshness branch** (retire the closed task's checkpoints in
   one transaction and ack — never produces notifications).
4. ``match-rules`` (the eligibility rule).
5. ``resolve-recipients`` with per-specifier isolation and union dedup.
6. ``commit`` — one DSQL transaction per recipient (unique key → skip-row);
   deterministic recipient order (sorted by user id).
7. ``dedup-marker`` — **after the commit succeeds**, conditional
   ``attribute_not_exists(event_id)`` write, TTL 7 d, **best-effort** (a
   write failure is logged + metric'd, never fails the message).
8. ``announce-live`` (fail-open).
9. ``send-email`` (bounded retries; the outcome updates the delivery row +
   the in-app sibling + a state-change outbox row on transition). After the
   sends, any rows this invocation's dedup skip left ``pending`` (a previous
   invocation committed them and died before its sends) are re-sent — RC-N2
   recovery.

SQS ESM × 3, batch 10, ``ReportBatchItemFailures``. Failure classification:
transient raise → redelivery → DLQ after 5; permanent → ack.

**Message contract:** ``MessageBody`` = the EventBridge event JSON whose
``detail`` is exactly the CloudEvents envelope (delivered unchanged by the
hub). The consumer takes ``detail.data.eventId``, ``detail.correlationid``
and ``detail.orderid``.
"""

from __future__ import annotations

import json
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.db import transaction
from galaxy_common.observability import (
    new_correlation_id,
    resolve_correlation_value,
    setup_observability,
    use_correlation,
)

from notifications import (
    dedup,
    deps,
    events,
    matcher,
    notify,
    repository,
    resolution,
)

__all__ = ["handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()

#: The three component-scoped delivery queues (the hub derives the queue name
#: ``galaxy-eventhub-<consumerId>`` from the registration's callback) and the
#: component prefix each accepts (TM-7 — defense-in-depth: a misrouted or
#: forged delivery can never trigger notifications through the wrong
#: consumer leg).
_QUEUE_LEGS: dict[str, str] = {
    "galaxy-eventhub-notifications-po": "galaxy.product-ordering.",
    "galaxy-eventhub-notifications-orch": "galaxy.orchestration.",
    "galaxy-eventhub-notifications-pm": "galaxy.project-management.",
}

#: The hub probe traffic (acked silently — a broad listener can see it).
_CANARY_PREFIX = "galaxy.eventhub.canary."

#: The freshness-branch event (ADR-0027 — a freshness aid, never a
#: correctness dependency).
_TASK_STATE_CHANGE = "ProjectTaskStateChangeEvent"

#: The terminal task states (the project-management contract: ``completed``
#: and ``bypassed`` are terminal).
_TERMINAL_TASK_STATES = frozenset({"completed", "bypassed"})


class PermanentRejectError(Exception):
    """A permanent reject (invalid envelope, component-prefix mismatch,
    unknown queue) — logged + acked, never retried."""


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


def _queue_name(record: dict[str, Any]) -> str:
    """The delivery queue's name from the record's ``eventSourceARN``
    (``arn:aws:sqs:<region>:<account>:<queue-name>``)."""
    arn = str(record.get("eventSourceARN", ""))
    return arn.rsplit(":", 1)[-1] if arn else ""


def _expected_prefix(record: dict[str, Any]) -> str:
    """The component prefix the arrived queue accepts (TM-7). An unknown
    queue is a permanent reject (the ESM wiring is a deployment defect)."""
    queue = _queue_name(record)
    prefix = _QUEUE_LEGS.get(queue)
    if prefix is None:
        raise PermanentRejectError(f"unknown delivery queue '{queue}'")
    return prefix


def _parse_envelope(record: dict[str, Any]) -> dict[str, Any]:
    """Step 1 — the EventBridge JSON whose ``detail`` is the CloudEvents
    envelope. An invalid envelope is a permanent reject (corruption defense
    only — the hub boundary already validated it)."""
    try:
        body: Any = json.loads(record.get("body", ""))
    except (json.JSONDecodeError, TypeError):
        raise PermanentRejectError("message body is not valid JSON") from None
    if not isinstance(body, dict):
        raise PermanentRejectError("message body is not a JSON object")
    detail = body.get("detail")
    if not isinstance(detail, dict):
        raise PermanentRejectError("envelope 'detail' is missing or not an object")
    event_type = detail.get("type")
    if not isinstance(event_type, str) or not event_type:
        raise PermanentRejectError("envelope 'type' is missing")
    data = detail.get("data")
    if not isinstance(data, dict) or not data.get("eventId"):
        raise PermanentRejectError("envelope 'data.eventId' is missing")
    return detail


def _order_id_of(detail: dict[str, Any], data: dict[str, Any]) -> str | None:
    """The order id: the ``orderid`` extension first; the product-ordering
    events' ``data.event.productOrder.id`` as the fallback."""
    extension = detail.get("orderid")
    if isinstance(extension, str) and extension:
        return extension
    event = data.get("event")
    if isinstance(event, dict):
        order = event.get("productOrder")
        if isinstance(order, dict) and order.get("id"):
            return str(order["id"])
    return None


def _freshness_branch(detail: dict[str, Any]) -> None:
    """Step 3's freshness leg: ``ProjectTaskStateChangeEvent`` retires the
    closed task's checkpoints in one transaction and acks — it never
    produces notifications (ADR-0027: a missed one is corrected by the next
    sweep)."""
    data = detail.get("data") or {}
    event = data.get("event") or {}
    task = event.get("projectTask") or {}
    task_id = task.get("id")
    status = str(task.get("status", ""))
    if not task_id or status not in _TERMINAL_TASK_STATES:
        return  # a non-terminal transition (or a malformed payload): nothing to retire

    def work(conn: Any) -> None:
        repository.retire_checkpoints(conn, str(task_id))

    transaction(work, provider=deps.get_provider())
    _metrics.add_metric("SweepCheckpointsRetired", "Count", 1)


def _recover_stranded_sends(source_event_id: str) -> None:
    """RC-N2 recovery: re-send the email rows a previous (crashed) invocation
    committed but never sent — the marker ack or the unique-key skip would
    otherwise strand them at ``pending`` forever. The resulting
    state-change outbox rows leave via the shared publish tail. Transient
    failures **propagate** (the message fails → SQS redelivery owns the
    retry — the same classification as every other transient fault)."""
    outbox_rows = notify.recover_pending_sends(
        source_event_id, provider=deps.get_provider()
    )
    if outbox_rows:
        events.binding(deps.get_provider()).publish(outbox_rows)


def _process_record(
    record: dict[str, Any], rules: list[dict[str, Any]] | None
) -> tuple[list[dict[str, Any]], str]:
    """One message through the pinned pipeline; returns
    ``(enabled_rules_after, outcome)``. Raises :class:`PermanentRejectError`
    for permanent rejects; transient faults propagate (the batch reports the
    item failure → redelivery → DLQ)."""
    prefix = _expected_prefix(record)
    detail = _parse_envelope(record)
    event_type: str = str(detail["type"])

    # Canary probe traffic: silent ack.
    if event_type.startswith(_CANARY_PREFIX):
        return rules or [], "canary"

    # TM-7: the component-prefix check (mismatch → permanent reject).
    if not event_type.startswith(prefix):
        _logger.warning(
            "component-prefix mismatch — permanent reject",
            extra={
                "outcome": "rejected-permanent",
                "reason": "component-prefix-mismatch",
            },
        )
        raise PermanentRejectError(
            f"event component does not match the queue leg: {event_type}"
        )

    data: dict[str, Any] = detail["data"]
    event_id = str(data["eventId"])
    correlation_id = resolve_correlation_value(
        detail.get("correlationid") or data.get("correlationId")
    )

    # Step 2 — the dedup read (present → ack, no effect).
    if dedup.marker_exists(event_id):
        _metrics.add_metric("NotificationsDedupSkipped", "Count", 1)
        # RC-N2: the marker proves a previous invocation committed — but it
        # may have died before the email sends (the crash window between
        # step 6 and step 9). Recover any rows still pending for this source
        # before acking (a no-op point lookup when nothing was stranded).
        _recover_stranded_sends(event_id)
        return rules or [], "duplicate"

    # Step 3 — load rules (per batch) / the freshness branch.
    if event_type.endswith("." + _TASK_STATE_CHANGE):
        _freshness_branch(detail)
        return rules or [], "freshness"

    if rules is None:

        def load(conn: Any) -> list[dict[str, Any]]:
            return repository.load_enabled_rules(conn)

        rules = transaction(load, provider=deps.get_provider())

    # Step 4 — match.
    matched = [rule for rule in rules if matcher.rule_matches(rule, event_type, data)]
    if not matched:
        return rules, "no-match"
    _metrics.add_metric("NotificationsRulesMatched", "Count", len(matched))

    order_id = _order_id_of(detail, data)
    raw_event = data.get("event")
    event: dict[str, Any] = raw_event if isinstance(raw_event, dict) else {}
    event_state: str | None = None
    product_order = event.get("productOrder")
    if isinstance(product_order, dict) and product_order.get("state"):
        event_state = str(product_order["state"])
    event_time = (
        data.get("eventTime") if isinstance(data.get("eventTime"), str) else None
    )

    all_outbox_rows: list[Any] = []
    all_created: list[notify.CreatedNotification] = []

    for rule in matched:
        # Step 5 — resolve recipients (per-specifier isolation; a source
        # down raises → the message fails → SQS redelivery owns the retry).
        context = resolution.EventContext(
            source_ref=event_id,
            correlation_id=correlation_id,
            order_id=order_id,
            event_state=event_state,
            event_time=event_time,
        )
        result = resolution.resolve_specifiers(
            rule.get("recipient_specifiers") or [], context
        )
        if result.unresolved:
            _metrics.add_metric(
                "NotificationsUnresolved", "Count", len(result.unresolved)
            )
        # NOTE: a plan with zero recipients still commits — the unresolved
        # records are the operations-visible outcome (the event continues;
        # per-specifier isolation).

        # Step 6 — commit (one transaction per recipient; deterministic
        # order; the unique key is the authoritative dedup).
        plan = notify.NotificationPlan(
            rule=rule,
            source_event_id=event_id,
            correlation_id=correlation_id,
            recipients=result.recipients,
            unresolved=result.unresolved,
            order_id=order_id,
            event_type=matcher.event_name_of(event_type),
            event_state=event_state,
            event_time=event_time,
        )
        created = notify.commit_plan(plan, provider=deps.get_provider())
        all_created.extend(created)
        for item in created:
            all_outbox_rows.extend(item.outbox_rows)
        _metrics.add_metric("NotificationsCreated", "Count", len(created))

    # Step 7 — the post-commit dedup marker (TM-2 ordering — best-effort).
    dedup.write_marker_best_effort(event_id)

    # The hub announcements leave via the shared post-commit tail (never
    # raises; the sweeper recovers).
    if all_outbox_rows:
        events.binding(deps.get_provider()).publish(all_outbox_rows)

    # Step 8 — the live per-user announcement (fail-open, D7).
    for item in all_created:
        if item.in_app_row is not None:
            from notifications import announce

            announce.announce_live(item.recipient.user_id, item.in_app_row)

    # Step 9 — the bounded email sends (after commit, outside the bound).
    email_outbox_rows = notify.send_emails(all_created, provider=deps.get_provider())
    if email_outbox_rows:
        events.binding(deps.get_provider()).publish(email_outbox_rows)

    # RC-N2: a previous invocation may have committed this source's rows and
    # died before the sends — the dedup unique key skipped them here
    # (email_row_id None), so send_emails skipped them too. Recover any rows
    # still pending for this source (gated on a skipped email row: a fresh
    # commit that created every row never strands one).
    if any(item.email_row_id is None for item in all_created):
        _recover_stranded_sends(event_id)

    return rules, "processed"


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """SQS event-source handler: process each message; report batch item
    failures for the transient ones (``ReportBatchItemFailures``)."""
    records = event.get("Records", []) if isinstance(event, dict) else []
    failures: list[dict[str, str]] = []
    rules: list[dict[str, Any]] | None = None  # loaded once per batch (D8)
    for record in records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        attempt = _attempt_count(record)
        correlation_id = new_correlation_id()
        try:
            with use_correlation(correlation_id):
                rules, outcome = _process_record(record, rules)
        except PermanentRejectError as exc:
            # Permanent: logged + acked, never retried.
            _logger.warning(
                "event message rejected permanently (logged + acked)",
                extra={
                    "outcome": "rejected-permanent",
                    "correlation_id": correlation_id,
                    "attempt": attempt,
                    "reason": str(exc)[:200],
                },
            )
            _metrics.add_metric("NotificationsConsumed", "Count", 1)
            continue
        except Exception as exc:  # noqa: BLE001 — classify per message
            # Transient: report the batch item failure (redelivery → DLQ
            # after 5).
            _logger.warning(
                "event message failed transiently (redelivery → DLQ after 5)",
                extra={
                    "outcome": "failed-transient",
                    "correlation_id": correlation_id,
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                },
            )
            _metrics.add_metric("NotificationsConsumed", "Count", 1)
            if message_id:
                failures.append({"itemIdentifier": message_id})
            continue
        _logger.info(
            "event message processed",
            extra={
                "outcome": outcome,
                "correlation_id": correlation_id,
                "attempt": attempt,
            },
        )
        _metrics.add_metric("NotificationsConsumed", "Count", 1)
    return {"batchItemFailures": failures}
