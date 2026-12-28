"""The ``orchestration.coordinator`` Lambda — plain, event-driven (no durable
execution at order level, so orders can stay open past 12 months).

SQS ESM entry over the hub delivery queue (batch 10, ``ReportBatchItemFailures``)
with the pinned envelope validation (TM-ORCH-04), a dedupe claim on the shared
``galaxy-event-dedupe`` table, and the four branches:

* ``galaxy.service-ordering.ServiceOrderCreateEvent`` → **plan build** (the
  shared idempotent module, task 4.3) then start the ready items;
* ``galaxy.orchestration.PlanItemStateChangeEvent`` /
  ``PlanItemFalloutEvent`` (own) → **advance** (task 6.2): re-read state from
  DSQL, start newly eligible items, roll the plan up, upsert the order status,
  invoke the started items and send the upstream reports;
* ``galaxy.product-ordering.ProductOrderCreateEvent`` (a revision) →
  **amendment** (task 6.3): wait until service-ordering has applied the
  revision, then the shared diff/apply handler;
* ``galaxy.service-ordering.CancelServiceOrderCreateEvent`` →
  **cancellation** (task 6.4): the shared PONR-aware cancellation handler.

**Envelope validation (TM-ORCH-04, pinned).** Before any branch runs, the
``source`` must equal the expected component for the registration the message
arrived on and the ``type`` must be in the known contracted set; any other
failure (missing/unknown ``source``, unknown ``type``, malformed envelope) is
a **permanent reject** — logged + acked, never executed, never retried (no DLQ
loop, no state touched).

**Events are triggers, not data sources — including the coordinator's own
events (TM-ORCH-04).** Every branch re-reads item/plan state from DSQL and
computes transitions from committed rows (conditional ``UPDATE … WHERE
state='pending'`` guards + OCC), never from event payload data; a spoofed or
stale event drives no transition.

Per-message classification: permanent (envelope reject, 400/404-class business
outcome) → log + ack; transient (503 dependency, OCC, a report 409) → release
the dedupe claim + report a batch item failure → SQS redelivery → DLQ after 5.
Every message emits a structured outcome log.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError

from galaxy_common import TmfApiError, db, tmf_error_response
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)
from orchestration import (
    audit,
    commands,
    deps,
    domain,
    events,
    plan_builder,
    repository,
)

__all__ = [
    "CONSUMER_ID",
    "DEDUPE_TTL_S",
    "KNOWN_EVENT_SOURCES",
    "PermanentReject",
    "RevisionPending",
    "handler",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = Metrics()

#: The consumer's identity (the dedupe key prefix ``{coordinator}#{eventId}``).
CONSUMER_ID = "orchestration-coordinator"

#: Dedupe claim TTL: 7 days (design › Data model — DynamoDB).
DEDUPE_TTL_S = 7 * 24 * 3600

#: The known contracted event types → the expected envelope ``source`` for the
#: registration they arrive on (TM-ORCH-04). A message whose ``source`` does
#: not match its ``type``'s component — or whose ``type`` is not in this set —
#: is a permanent reject (logged + acked, never executed, never retried).
KNOWN_EVENT_SOURCES: dict[str, str] = {
    "galaxy.service-ordering.ServiceOrderCreateEvent": "urn:galaxy:service-ordering",
    "galaxy.service-ordering.CancelServiceOrderCreateEvent": (
        "urn:galaxy:service-ordering"
    ),
    "galaxy.product-ordering.ProductOrderCreateEvent": "urn:galaxy:product-ordering",
    "galaxy.orchestration.PlanItemStateChangeEvent": "urn:galaxy:orchestration",
    "galaxy.orchestration.PlanItemFalloutEvent": "urn:galaxy:orchestration",
}

_SERVICE_ORDER_CREATE = "galaxy.service-ordering.ServiceOrderCreateEvent"
_CANCEL_SERVICE_ORDER_CREATE = "galaxy.service-ordering.CancelServiceOrderCreateEvent"
_PRODUCT_ORDER_CREATE = "galaxy.product-ordering.ProductOrderCreateEvent"
_PLAN_ITEM_STATE_CHANGE = "galaxy.orchestration.PlanItemStateChangeEvent"
_PLAN_ITEM_FALLOUT = "galaxy.orchestration.PlanItemFalloutEvent"

#: The plan states that accept an amendment/cancellation re-entry (the shared
#: handlers pin these; the coordinator logs + acks anything else).
_PERMANENT_KINDS = frozenset({400, 403, 404, 409})

#: Upper bound on the TMF ``Error.message`` logged with a permanent rejection
#: (a bounded structured log — threat-model R-4).
_MAX_LOG_MESSAGE_LENGTH = 500


class PermanentReject(Exception):
    """An envelope-validation failure (TM-ORCH-04): logged + acked, never
    executed, never retried — the message can never become valid by
    redelivery."""


class RevisionPending(Exception):
    """Service-ordering has not applied the revision yet (the amendment
    branch's wait): a **transient** failure → SQS redelivery. The diff is
    recomputed from committed state, so a retry re-derives the same result."""


# --------------------------------------------------------------------------
# Dedupe claim (the shared galaxy-event-dedupe table; the service-ordering
# consumer pattern)
# --------------------------------------------------------------------------


def _dedupe_table() -> str:
    return os.environ.get("GALAXY_DEDUPE_TABLE", "galaxy-event-dedupe")


def _claim_or_skip(event_id: str) -> bool:
    """Conditional PutItem claim; returns False when the event is a duplicate
    (the claim exists — processed or being processed)."""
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
            _logger.info(
                "duplicate event skipped (dedupe claim exists)",
                extra={"eventId": event_id},
            )
            return False
        raise
    return True


def _release_claim(event_id: str) -> None:
    """Release the dedupe claim so a post-fix redrive can reprocess (the
    transient-failure mechanics)."""
    try:
        deps.get_dedupe_client().Table(_dedupe_table()).delete_item(
            Key={"consumer_event_id": f"{CONSUMER_ID}#{event_id}"},
        )
    except Exception as exc:  # noqa: BLE001 — releasing is best-effort
        _logger.warning(
            "dedupe claim release failed",
            extra={"eventId": event_id, "error_type": type(exc).__name__},
        )


# --------------------------------------------------------------------------
# Envelope validation (TM-ORCH-04)
# --------------------------------------------------------------------------

#: The three hub delivery queues (design › Integration Q6 — the m-1253
#: decision): each queue is fed by exactly ONE registration (one consumer_id /
#: source component), so an event's ``source`` is validated against the
#: consuming queue's component with no cross-source ambiguity. The hub derives
#: the delivery-queue name from the consumer_id (``galaxy-eventhub-
#: <consumerId>``), so the queue name (from the SQS ``eventSourceARN``) carries
#: the consumer_id as its suffix.
_CONSUMER_COMPONENTS: dict[str, str] = {
    "orchestration-so": "urn:galaxy:service-ordering",
    "orchestration-po": "urn:galaxy:product-ordering",
    "orchestration-self": "urn:galaxy:orchestration",
}


def _queue_component(record: dict[str, Any]) -> str | None:
    """The expected source component for the queue a record arrived on (the
    registration it arrived on — TM-ORCH-04). The three delivery queues are fed
    by one registration each (Q6 / m-1253); the queue name (from the SQS
    ``eventSourceARN``) carries the consumer_id as its suffix. Returns ``None``
    for a missing/unknown queue (fail closed — a permanent reject)."""
    arn = record.get("eventSourceARN")
    if not isinstance(arn, str) or not arn:
        return None
    queue_name = arn.rsplit(":", 1)[-1]
    for consumer_id, component in _CONSUMER_COMPONENTS.items():
        if queue_name.endswith(consumer_id):
            return component
    return None


def _validate_envelope(body: Any, queue_component: str | None) -> dict[str, Any]:
    """Validate the EventBridge event JSON's ``detail`` envelope against the
    registration it arrived on — the consuming queue's component (TM-ORCH-04,
    pinned); returns the ``detail`` dict. Any failure is a :class:`PermanentReject`
    (logged + acked, never executed, never retried)."""
    if not isinstance(body, dict):
        raise PermanentReject("message body is not a JSON object")
    detail = body.get("detail")
    if not isinstance(detail, dict):
        raise PermanentReject("EventBridge event carries no detail envelope")
    # TM-ORCH-04 (1): the source must equal the expected component for the
    # registration the event arrived on — the consuming queue's component (the
    # three delivery queues are fed by one registration each, Q6 / m-1253). A
    # missing/unknown queue fails closed.
    if queue_component is None:
        raise PermanentReject("record carries no known delivery-queue source")
    source = detail.get("source")
    if source != queue_component:
        raise PermanentReject(
            f"envelope source {source!r} does not match the consuming queue's "
            f"component {queue_component!r}"
        )
    # TM-ORCH-04 (2): the type must be in the known set for that source.
    event_type = detail.get("type")
    if not isinstance(event_type, str) or event_type not in KNOWN_EVENT_SOURCES:
        raise PermanentReject(f"unknown event type {event_type!r}")
    if KNOWN_EVENT_SOURCES[event_type] != source:
        raise PermanentReject(
            f"event type {event_type!r} is not a known type for source {source!r}"
        )
    data = detail.get("data")
    if not isinstance(data, dict):
        raise PermanentReject("envelope carries no data payload")
    event_id = data.get("eventId")
    if not event_id or not isinstance(event_id, str):
        raise PermanentReject("envelope carries no eventId")
    return detail


# --------------------------------------------------------------------------
# The advance core (shared by the plan-build and item-event branches)
# --------------------------------------------------------------------------


def _item_views(items: list[dict[str, Any]]) -> list[domain.ItemView]:
    return [domain.ItemView.from_row(item) for item in items]


def _advance_plan(plan_id: str, *, correlation_id: str) -> str:
    """The advance core (design › Plan coordinator): re-read the plan + items
    from DSQL (the event is a trigger), compute the ready items, mark newly
    eligible ``pending → running`` (conditional UPDATE + outbox), roll the plan
    up + upsert the order status (separate plan-level transaction), then — after
    commit — invoke the started items and send the upstream reports.

    Returns the outcome string for the structured log."""

    def load(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        plan = repository.load_plan(conn, plan_id)
        if plan is None:
            raise PermanentReject(f"no processFlow with id {plan_id}")
        return plan, repository.load_items_for_plan(conn, plan_id)

    plan, items = db.transaction(load, provider=deps.get_provider())
    item_views = _item_views(items)

    # The pre-transaction running/waiting snapshot (the firstActivity signal
    # needs "nothing running before"); events are triggers, not data sources.
    had_running_before = any(
        view.state in {"running", "waiting"} for view in item_views
    )

    # Persist the PONR facts the items have crossed (own or ancestor) — the
    # monotonic true-only guard; the reports read the committed fact.
    crossed: list[str] = []
    for view in item_views:
        if not view.past_ponr and domain.compute_past_ponr(item=view, items=item_views):
            crossed.append(view.id)

    ready_ids = domain.compute_ready_items(plan_state=plan["state"], items=item_views)

    def start_work(conn: Any) -> list[dict[str, Any]]:
        started: list[dict[str, Any]] = []
        for item_id in crossed:
            repository.set_item_past_ponr(conn, item_id)
        for item_id in ready_ids:
            row = repository.load_item(conn, item_id)
            if row is None:
                continue
            generation = int(row["execution_generation"])
            attempt = int(row["attempt"])
            if repository.start_item(
                conn, item_id, execution_generation=generation, attempt=attempt
            ):
                started_row = repository.load_item(conn, item_id)
                assert started_row is not None
                events.write_outbox(
                    conn,
                    events.item_state_change_spec(
                        started_row, previous_state="pending"
                    ),
                    correlation_id=correlation_id,
                )
                # add-entity-audit-trail (design › Workflows 1): the item's
                # pending → running transition, in this same transaction.
                # Actor = component/``system`` (no JWT on the event path).
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=item_id,
                    action="stateChange",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=str(started_row["product_order_id"]),
                    old_values={"state": "pending"},
                    new_values={"state": "running"},
                )
                started.append(started_row)
        return started

    started = db.transaction(start_work, provider=deps.get_provider())

    # The plan-level roll-up + order status (a separate small transaction —
    # the plan row is the OCC hot spot; aggregates derive from the item rows).
    def rollup_work(conn: Any) -> None:
        fresh_plan = repository.load_plan(conn, plan_id)
        assert fresh_plan is not None
        fresh_items = repository.load_items_for_plan(conn, plan_id)
        fresh_views = _item_views(fresh_items)
        new_state = domain.compute_plan_rollup(
            plan_state=fresh_plan["state"], items=fresh_views
        )
        jeopardy = domain.compute_plan_jeopardy(items=fresh_views)
        effective_state = fresh_plan["state"]
        if new_state is not None and new_state != fresh_plan["state"]:
            if domain.can_transition_plan(fresh_plan["state"], new_state):
                repository.update_plan_state(
                    conn, plan_id, state=new_state, jeopardy=jeopardy
                )
                effective_state = new_state
                events.write_outbox(
                    conn,
                    events.plan_state_change_spec(
                        {**fresh_plan, "state": new_state},
                        previous_state=fresh_plan["state"],
                    ),
                    correlation_id=correlation_id,
                )
                # add-entity-audit-trail (design › Workflows 1): the roll-up's
                # plan-state change, in this same transaction. Actor =
                # component/``system`` (no JWT on the event path).
                audit.write(
                    conn,
                    entity_type="plan",
                    entity_id=plan_id,
                    action="stateChange",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=str(fresh_plan["product_order_id"]),
                    old_values={"state": fresh_plan["state"]},
                    new_values={"state": new_state},
                )
        elif jeopardy != fresh_plan["jeopardy"]:
            # Keep the rolled-up jeopardy flag current even when the state
            # does not move (an item entered/left jeopardy).
            repository.update_plan_state(
                conn, plan_id, state=fresh_plan["state"], jeopardy=jeopardy
            )
        counts = domain.compute_order_status_counts(items=fresh_views)
        repository.upsert_order_status(
            conn,
            product_order_id=fresh_plan["product_order_id"],
            service_order_id=fresh_plan["service_order_id"],
            plan_id=plan_id,
            state=effective_state,
            jeopardy=jeopardy,
            items_total=counts.items_total,
            items_completed=counts.items_completed,
            items_running=counts.items_running,
            items_pending=counts.items_pending,
            items_failed=counts.items_failed,
        )

    db.transaction(rollup_work, provider=deps.get_provider())

    # Post-commit: invoke the started items (async, qualified alias, execution
    # name) and send the upstream reports.
    _invoke_items(started)
    _send_reports(
        plan_id, correlation_id=correlation_id, had_running_before=had_running_before
    )
    return f"advanced:{len(started)}"


def _invoke_items(started: list[dict[str, Any]]) -> None:
    """Async-invoke each started item's durable execution (qualified alias
    ``live``, execution name ``<planItemId>-g<gen>-a<attempt>``, the stable
    tuple payload). A ``DurableExecutionAlreadyStarted`` is a benign no-op (the
    state guard is the primary defense); any other failure is absorbed — the
    sweeper re-invokes unconfirmed starts (D3)."""
    arn = deps.plan_item_function_arn()
    for item in started:
        generation = int(item["execution_generation"])
        attempt = int(item["attempt"])
        execution_name = f"{item['id']}-g{generation}-a{attempt}"
        payload = json.dumps(
            {
                "planItemId": item["id"],
                "executionGeneration": generation,
                "attempt": attempt,
            }
        ).encode("utf-8")
        try:
            deps.get_lambda_client().invoke(
                FunctionName=arn,
                InvocationType="Event",
                DurableExecutionName=execution_name,
                Payload=payload,
            )
        except Exception as exc:  # noqa: BLE001 — AlreadyStarted is benign;
            # any other failure degrades to a recovered duplicate (the sweeper
            # reconciles). The error names only the exception type.
            _logger.info(
                "item invoke absorbed (benign duplicate or sweeper-reconciled)",
                extra={"itemId": item["id"], "failure": type(exc).__name__},
            )


def _ponr_facts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The per-item ``pastPONR`` facts for the service-order report (deduped by
    service-order-item id; ``pastPONR`` is ``true``-only)."""
    facts: dict[str, dict[str, Any]] = {}
    for item in items:
        if item.get("past_ponr"):
            soi_id = str(item.get("service_order_item_id", ""))
            if soi_id:
                facts[soi_id] = {"itemId": soi_id, "pastPONR": True}
    return list(facts.values())


def _send_reports(
    plan_id: str, *, correlation_id: str, had_running_before: bool
) -> None:
    """Map the plan state to the fulfillment-report signals and deliver them to
    the service order (with the per-item PONR facts) and the product order,
    keyed ``<planId>-<signal>-<generation>``. A **409** from the owning
    component raises :class:`upstream_client.ReportRejected` — the coordinator
    treats it as transient (release the dedupe claim + redelivery), never
    fatal: a report never moves an order against its state machine (D9)."""

    def load(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        plan = repository.load_plan(conn, plan_id)
        assert plan is not None
        return plan, repository.load_items_for_plan(conn, plan_id)

    plan, items = db.transaction(load, provider=deps.get_provider())
    item_views = _item_views(items)
    signals = domain.map_report_signals(
        items=item_views,
        plan_state=plan["state"],
        had_running_before=had_running_before,
    )
    if not signals:
        return
    ponr_items = _ponr_facts(items) or None
    generation = int(plan["generation"])
    service_client = deps.get_upstream_client()
    product_client = deps.get_product_ordering_client()
    for signal in signals:
        key = f"{plan_id}-{signal}-{generation}"
        service_client.report_fulfillment_status(
            plan["service_order_id"],
            signal=signal,
            items=ponr_items,
            idempotency_key=key,
        )
        product_client.report_fulfillment_status(
            plan["product_order_id"],
            signal=signal,
            idempotency_key=key,
        )


# --------------------------------------------------------------------------
# The branches
# --------------------------------------------------------------------------


def _plan_build_branch(service_order_id: str, *, correlation_id: str) -> str:
    """``ServiceOrderCreateEvent`` → build the plan (the shared idempotent
    module) then start the ready items. A duplicate creation event finds the
    plan and publishes nothing further; the advance is idempotent."""
    result = plan_builder.build_plan_for_service_order(
        service_order_id, correlation_id=correlation_id
    )
    outcome = _advance_plan(result.plan["id"], correlation_id=correlation_id)
    return f"built(created={result.created}):{outcome}"


def _amendment_branch(product_order_id: str, *, correlation_id: str) -> str:
    """``ProductOrderCreateEvent`` (a revision) → wait until service-ordering
    has applied the revision, then the shared diff/apply handler.

    The revised product order carries the ``orderRelationship`` supplements
    reference to the original; the plan is resolved from the original product
    order. The wait re-reads the service order until an item carries the
    revision ref (a changed item) or the service order already covers the
    product order's items (an added item) — transient → SQS redelivery; the
    diff is recomputed from committed state, so a retry re-derives the same
    result."""
    product_client = deps.get_product_ordering_client()
    order = product_client.get_product_order(product_order_id)
    referenced = _supplements_reference(order)
    if referenced is None:
        # Not a revision (a fresh product order) — the plan-build branch owns
        # it; no amendment to diff.
        return "not-a-revision"

    def find_plan(conn: Any) -> dict[str, Any] | None:
        return repository.load_plan_by_product_order(conn, referenced)

    plan = db.transaction(find_plan, provider=deps.get_provider())
    if plan is None:
        # No plan for the original product order yet — nothing to amend.
        return "no-plan"

    revision_ref = product_order_id
    _wait_for_revision(plan["service_order_id"], revision_ref=revision_ref)
    outcome = commands.apply_amendment(
        plan["id"], revision_ref, correlation_id=correlation_id
    )
    if outcome.status == "applied":
        # RC-6 (m-1213): start the amendment-added items. The advance core
        # computes the newly eligible items and starts them (design Flow 4:
        # "new items pending → coordinator starts eligible ones"). Without this
        # the added items wait for the NEXT item event to advance the plan — and
        # stall forever if no in-flight item remains to emit one.
        _advance_plan(plan["id"], correlation_id=correlation_id)
    return f"amendment:{outcome.status}"


def _supplements_reference(order: dict[str, Any]) -> str | None:
    """The original product order id when the order carries an
    ``orderRelationship`` entry with ``relationshipType: "supplements"`` (the
    revision mechanism), else None."""
    for relationship in order.get("orderRelationship") or []:
        if (
            isinstance(relationship, dict)
            and relationship.get("relationshipType") == "supplements"
        ):
            reference = relationship.get("id")
            if isinstance(reference, str) and reference:
                return reference
    return None


def _wait_for_revision(service_order_id: str, *, revision_ref: str) -> None:
    """Wait until service-ordering has applied the revision (the service
    order reflects it): an item carries the revision ref (a changed item) or
    the service order already covers the product order's items (an added
    item). Not yet → a transient error → SQS redelivery (the diff is
    recomputed from committed state, so a retry re-derives the same result)."""
    order = deps.get_upstream_client().get_service_order(service_order_id)
    soi_items = [
        soi for soi in order.get("serviceOrderItem") or [] if isinstance(soi, dict)
    ]
    applied = any(soi.get("lastAppliedRevisionId") == revision_ref for soi in soi_items)
    if not applied:
        # An added-item revision: service-ordering inserts new items without a
        # revision stamp; the revision is applied once the service order covers
        # the **revised** product order's desired item ids (the revision ref is
        # the revised product order id).
        product_order = deps.get_product_ordering_client().get_product_order(
            revision_ref
        )
        desired = {
            str(item.get("id"))
            for item in product_order.get("productOrderItem") or []
            if isinstance(item, dict) and item.get("id")
        }
        covered = {
            str(soi.get("productOrderItemId"))
            for soi in soi_items
            if soi.get("productOrderItemId")
        }
        if desired and desired.issubset(covered):
            applied = True
    if not applied:
        raise RevisionPending(
            "service order has not applied the revision yet; redeliver"
        )


def _cancellation_branch(
    service_order_id: str, *, cancellation_ref: str, correlation_id: str
) -> str:
    """``CancelServiceOrderCreateEvent`` → the shared PONR-aware cancellation
    handler (plan → ``cancelling``, pending items cancelled in-transaction,
    pre-PONR running items get the cancel control callback, post-PONR items
    reported upstream), then the advance core sends the reports
    (``workMustStop`` + PONR facts). Duplicates dedupe and change nothing."""

    def find_plan(conn: Any) -> dict[str, Any] | None:
        return repository.load_plan_by_service_order(conn, service_order_id)

    plan = db.transaction(find_plan, provider=deps.get_provider())
    if plan is None:
        return "no-plan"
    outcome = commands.apply_cancellation(
        plan["id"], cancellation_ref, correlation_id=correlation_id
    )
    if outcome.status == "accepted":
        _advance_plan(plan["id"], correlation_id=correlation_id)
    return f"cancellation:{outcome.status}"


# --------------------------------------------------------------------------
# Per-message processing + the SQS ESM handler
# --------------------------------------------------------------------------


def _process(record: dict[str, Any]) -> tuple[str, str | None, str]:
    """Run one message; return ``(outcome, order_id, correlation_id)``.

    Raises :class:`PermanentReject` (or a permanent ``TmfApiError``) for the
    caller to ack, or a transient exception for redelivery."""
    try:
        body: Any = json.loads(record.get("body", ""))
    except (json.JSONDecodeError, TypeError):
        raise PermanentReject("message body is not valid JSON") from None
    # TM-ORCH-04: the consuming queue's component (the registration the event
    # arrived on — the three delivery queues, Q6 / m-1253) drives the source
    # validation; an unknown/missing queue fails closed.
    queue_component = _queue_component(record)
    detail = _validate_envelope(body, queue_component)

    event_type = str(detail["type"])
    event_id = str(detail["data"]["eventId"])
    orderid = detail.get("orderid")
    correlation_id = str(detail.get("correlationid") or new_correlation_id())
    subject = detail.get("subject")

    with use_correlation(correlation_id, str(orderid) if orderid else None):
        if not _claim_or_skip(event_id):
            return "duplicate", (str(orderid) if orderid else None), correlation_id

        if event_type == _SERVICE_ORDER_CREATE:
            if not isinstance(subject, str) or not subject:
                raise PermanentReject("ServiceOrderCreateEvent carries no subject")
            outcome = _plan_build_branch(subject, correlation_id=correlation_id)
            return outcome, (str(orderid) if orderid else None), correlation_id

        if event_type == _CANCEL_SERVICE_ORDER_CREATE:
            if not isinstance(subject, str) or not subject:
                raise PermanentReject(
                    "CancelServiceOrderCreateEvent carries no subject"
                )
            cancellation_ref = _cancellation_ref(detail, event_id)
            outcome = _cancellation_branch(
                subject,
                cancellation_ref=cancellation_ref,
                correlation_id=correlation_id,
            )
            return outcome, (str(orderid) if orderid else None), correlation_id

        if event_type == _PRODUCT_ORDER_CREATE:
            if not isinstance(orderid, str) or not orderid:
                raise PermanentReject("ProductOrderCreateEvent carries no orderid")
            outcome = _amendment_branch(orderid, correlation_id=correlation_id)
            return outcome, orderid, correlation_id

        # The coordinator's own item events → advance (the event is a trigger;
        # the branch re-reads state from DSQL).
        if not isinstance(subject, str) or not subject:
            raise PermanentReject("plan-item event carries no subject")
        outcome = _advance_item_event(subject, correlation_id=correlation_id)
        return outcome, (str(orderid) if orderid else None), correlation_id


def _cancellation_ref(detail: dict[str, Any], event_id: str) -> str:
    """The traceable cancellation ref: the ``cancelServiceOrder`` id when the
    event carries it, else the event id."""
    data = detail.get("data") or {}
    event = data.get("event") or {}
    cancel = event.get("cancelServiceOrder") or {}
    ref = cancel.get("id")
    return str(ref) if ref else event_id


def _advance_item_event(item_id: str, *, correlation_id: str) -> str:
    """The advance branch for an own item event: re-read the item, then the
    shared advance core (which re-reads the plan + all items from DSQL)."""

    def load(conn: Any) -> dict[str, Any] | None:
        return repository.load_item(conn, item_id)

    item = db.transaction(load, provider=deps.get_provider())
    if item is None:
        raise PermanentReject(f"no plan item with id {item_id}")
    return _advance_plan(str(item["plan_id"]), correlation_id=correlation_id)


def _is_permanent(exc: BaseException) -> bool:
    """True when retrying cannot help (log + ack): an envelope reject or a
    permanent ``TmfApiError`` (400/403/404/409). A report 409
    (:class:`upstream_client.ReportRejected`) and the amendment wait
    (:class:`RevisionPending`) are **transient** (they are not ``TmfApiError``
    and redelivery resolves them)."""
    if isinstance(exc, PermanentReject):
        return True
    return isinstance(exc, TmfApiError) and exc.kind.value in _PERMANENT_KINDS


def _tmf_error_fields(exc: BaseException) -> dict[str, Any] | None:
    """The TMF ``Error`` body of a permanent ``TmfApiError`` for the outcome
    log (threat-model D-3/R-4): the synchronous path returns this body to the
    caller; the asynchronous path logs it (code, reason, bounded message,
    status) so a rejection — such as an unregistered capability — stays
    traceable and names the capability. ``None`` for a non-``TmfApiError``
    permanent reject (an envelope reject has no TMF body)."""
    if not isinstance(exc, TmfApiError):
        return None
    status, body = tmf_error_response(exc)
    message = body.get("message")
    if isinstance(message, str) and len(message) > _MAX_LOG_MESSAGE_LENGTH:
        body["message"] = message[:_MAX_LOG_MESSAGE_LENGTH]
    body["status"] = str(status)
    return body


def _attempt_count(message: dict[str, Any]) -> int:
    attributes = message.get("attributes") or {}
    try:
        return int(str(attributes.get("approximateReceiveCount", "1")))
    except ValueError:
        return 1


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
            if _is_permanent(exc):
                _logger.warning(
                    "message rejected permanently (logged + acked)",
                    extra={
                        "outcome": "rejected-permanent",
                        "entry": "async",
                        "event_id": event_id,
                        "correlation_id": message_correlation,
                        "attempt": attempt,
                        "reason": getattr(exc, "reason", None),
                        "detail": str(exc)[:200],
                        "tmf_error": _tmf_error_fields(exc),
                    },
                )
                _metrics.add_dimension("outcome", "rejected-permanent")
                _metrics.add_metric("CoordinatorOutcomes", "Count", 1)
                continue  # ack — keep the claim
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
            _metrics.add_metric("CoordinatorOutcomes", "Count", 1)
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
        _metrics.add_dimension("outcome", "processed")
        _metrics.add_metric("CoordinatorOutcomes", "Count", 1)
    return {"batchItemFailures": failures}
