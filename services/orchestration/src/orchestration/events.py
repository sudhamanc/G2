"""EventSpec construction and publish ordering for the ten
``galaxy.orchestration.*`` event types (design › D12/D13 / Events; the three
add-four-date-model types are ``PlanItemDateChangeEvent``,
``PlanItemAtRiskRaisedEvent`` and ``PlanItemAtRiskClearedEvent``).

``source = urn:galaxy:orchestration``, subject = the affected resource id
(plan id / item id), extensions ``correlationid`` **and** ``orderid`` always
(every event is order-scoped), ``data.eventId`` == envelope ``id``; the
milestone rule (D13/m-1104): a step carrying a non-empty ``name`` is a
milestone step — the item execution publishes exactly one
``PlanMilestoneReachedEvent`` naming it.

Publish ordering (D12, the service-ordering precedent):

1. **In-transaction:** :func:`write_outbox` builds the envelope, runs
   ``assert_no_secrets`` on the FULL envelope (fail closed — TM-ORCH-11) and
   inserts the row **inside the caller's transaction**, so the state change
   and the event row commit atomically or not at all. Exactly one event per
   effect; a rejected command (400/403/404/409) raises before any row is
   written and publishes nothing.
2. **Post-commit:** :func:`publish_rows` publishes each committed row through
   the hub (:mod:`orchestration.deps` publisher, the dedicated M2M client
   bound to ``sourceComponent == "orchestration"``) with **absorbed
   failure** — a publish error never fails the request; the row stays
   unpublished and the outbox sweeper republishes it (retry ownership is
   layered, AGENTS.md §2.4). On success the row is marked published with a
   conditional ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper
   races are effect-free). Consumers dedupe on ``eventId``.

The builders are pure (no I/O): the coordinator (6.2), the item execution
(6.5–6.7) and the sweeper (6.8) construct specs from committed rows and hand
them to :func:`write_outbox` inside their own transactions.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import EventSpec, OutboxRow, OutboxWriter
from galaxy_common.outbox import OutboxBinding
from orchestration import config, deps

__all__ = [
    "COMPONENT",
    "OUTBOX_TABLE",
    "item_at_risk_cleared_spec",
    "item_at_risk_raised_spec",
    "item_date_change_spec",
    "item_fallout_spec",
    "item_state_change_spec",
    "jeopardy_cleared_spec",
    "jeopardy_raised_spec",
    "milestone_reached_spec",
    "milestone_specs_for_completion",
    "plan_create_spec",
    "plan_state_change_spec",
    "publish_rows",
    "write_outbox",
]

#: The source component (``source = urn:galaxy:<component>``).
COMPONENT = "orchestration"

#: The component outbox table (derived from py-common's ``OUTBOX_DDL``).
OUTBOX_TABLE = "orchestration_outbox"

#: One component's wiring of the shared post-commit publish tail (ADR-0032):
#: the registry table and the publisher factory (``deps.get_publisher``),
#: resolved per publish call. The shared tail owns the publish loop, the
#: absorbed failures, the ``PublishFailures`` metric and the conditional mark.
OUTBOX = OutboxBinding(table=OUTBOX_TABLE, publisher=deps.get_publisher)

_writer = OutboxWriter(OUTBOX_TABLE)


def _isoformat(value: Any) -> str | None:
    """Render a date column value as the contract's date-time string
    (``timestamptz`` reads back as ``datetime``; seeds may carry strings)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _add_capability_fields(body: dict[str, Any], item: dict[str, Any]) -> None:
    """Add the additive capability routing fields (add-capability-registry,
    design §7; asyncapi 1.1.0) to a ``planItem`` event body.

    Present only when the item row carries ``capability_name``: a manual item
    adds ``manualTaskId``, an automated capability item adds ``capability``
    and ``adapterKind`` only, and a fixed-system (or pre-existing) item is
    unchanged. ``completion_data`` is never read here — it is confined to
    ``orchestration_plan_item.completion_data`` and never enters any event
    payload (threat-model I-2/V-9)."""
    capability_name = item.get("capability_name")
    if not capability_name:
        return
    body["capability"] = str(capability_name)
    adapter_kind = item.get("adapter_kind")
    if adapter_kind is not None:
        body["adapterKind"] = str(adapter_kind)
    manual_task_id = item.get("manual_task_id")
    if manual_task_id is not None:
        body["manualTaskId"] = str(manual_task_id)


def _optional_str(value: Any) -> str | None:
    """Render a nullable text column value (enum source/derived status)."""
    return None if value is None else str(value)


# --------------------------------------------------------------------------
# EventSpec construction (pure — no I/O)
# --------------------------------------------------------------------------


def plan_create_spec(plan: dict[str, Any]) -> EventSpec:
    """``OrchestrationPlanCreateEvent`` — exactly one per created plan,
    subject the plan id, ``orderid`` the product order (asyncapi ›
    OrchestrationPlanCreateEventBody)."""
    plan_id = str(plan["id"])
    return EventSpec(
        component=COMPONENT,
        event_type="OrchestrationPlanCreateEvent",
        subject=plan_id,
        event={
            "orchestrationPlan": {
                "id": plan_id,
                "href": f"{config.API_BASE_PATH}/processFlow/{plan_id}",
                "@type": "ProcessFlow",
                "state": str(plan["state"]),
                "serviceOrderId": str(plan["service_order_id"]),
                "productOrderId": str(plan["product_order_id"]),
                "generation": int(plan["generation"]),
            }
        },
        order_id=str(plan["product_order_id"]),
    )


def plan_state_change_spec(
    plan: dict[str, Any], *, previous_state: str | None
) -> EventSpec:
    """``OrchestrationPlanStateChangeEvent`` — one per plan state change
    (incl. reaching ``cancelled``); the body carries the new state, the
    previous state and the generation (asyncapi ›
    OrchestrationPlanStateChangeEventBody). An accepted amendment re-publishes
    it with the state unchanged and the incremented generation (the
    generation is the plan-level change the projection consumes)."""
    body: dict[str, Any] = {"id": str(plan["id"]), "state": str(plan["state"])}
    if previous_state is not None:
        body["previousState"] = previous_state
    if plan.get("generation") is not None:
        body["generation"] = int(plan["generation"])
    return EventSpec(
        component=COMPONENT,
        event_type="OrchestrationPlanStateChangeEvent",
        subject=str(plan["id"]),
        event={"orchestrationPlan": body},
        order_id=str(plan["product_order_id"]),
    )


def item_state_change_spec(
    item: dict[str, Any], *, previous_state: str | None, past_ponr: bool = False
) -> EventSpec:
    """``PlanItemStateChangeEvent`` — one per plan-item state change, subject
    the item id (asyncapi › PlanItemStateChangeEventBody). ``pastPONR`` is
    present (true) **only** when this transition carried the item past its
    point of no return — the monotonic PONR fact reported upstream; never
    un-reported."""
    body: dict[str, Any] = {
        "id": str(item["id"]),
        "planId": str(item["plan_id"]),
        "state": str(item["state"]),
    }
    if previous_state is not None:
        body["previousState"] = previous_state
    if item.get("attempt") is not None:
        body["attempt"] = int(item["attempt"])
    if item.get("execution_generation") is not None:
        body["executionGeneration"] = int(item["execution_generation"])
    if item.get("step_id"):
        body["stepId"] = str(item["step_id"])
    if item.get("product_order_item_id") is not None:
        body["productOrderItemId"] = str(item["product_order_item_id"])
    if item.get("site_id") is not None:
        body["siteId"] = str(item["site_id"])
    if past_ponr:
        body["pastPONR"] = True
    _add_capability_fields(body, item)
    return EventSpec(
        component=COMPONENT,
        event_type="PlanItemStateChangeEvent",
        subject=str(item["id"]),
        event={"planItem": body},
        order_id=str(item["product_order_id"]),
    )


def item_fallout_spec(item: dict[str, Any], task: dict[str, Any]) -> EventSpec:
    """``PlanItemFalloutEvent`` — exactly one per item that exhausted its
    step retries; subject the item id (asyncapi › PlanItemFalloutEventBody).
    The body carries the item (state ``fallout``) and the fallout task's
    identifying fields — ``failureReason`` is the **redacted** reason (the
    caller redacts before persisting; the envelope guard is the backstop,
    TM-ORCH-06)."""
    plan_item: dict[str, Any] = {
        "id": str(item["id"]),
        "planId": str(item["plan_id"]),
        "state": "fallout",
    }
    _add_capability_fields(plan_item, item)
    if item.get("product_order_item_id") is not None:
        plan_item["productOrderItemId"] = str(item["product_order_item_id"])
    return EventSpec(
        component=COMPONENT,
        event_type="PlanItemFalloutEvent",
        subject=str(item["id"]),
        event={
            "planItem": plan_item,
            "falloutTask": {
                "id": str(task["id"]),
                "failureReason": str(task["failure_reason"]),
                "failureCode": task.get("failure_code"),
                "attempts": int(task["attempts"]),
            },
        },
        order_id=str(item["product_order_id"]),
    )


def jeopardy_raised_spec(item: dict[str, Any], *, reason: str) -> EventSpec:
    """``PlanJeopardyRaisedEvent`` — one jeopardy raise (subject the item
    id; asyncapi › PlanJeopardyEventBody): the item at risk, with the
    requested-date alias ``dueDate``, the ``slaBasisDate`` evaluated and the
    raise reason from the vocabulary (``wait-timeout``, ``sweeper-threshold``,
    ``forecast-slippage``, ``order-held``, ``fallout``)."""
    body: dict[str, Any] = {
        "id": str(item["id"]),
        "planId": str(item["plan_id"]),
        "jeopardy": True,
        "reason": reason,
    }
    _add_jeopardy_references(body, item)
    _add_capability_fields(body, item)
    return EventSpec(
        component=COMPONENT,
        event_type="PlanJeopardyRaisedEvent",
        subject=str(item["id"]),
        event={"planItem": body},
        order_id=str(item["product_order_id"]),
    )


def jeopardy_cleared_spec(item: dict[str, Any], *, reason: str) -> EventSpec:
    """``PlanJeopardyClearedEvent`` — one jeopardy clear (subject the item
    id): the risk cleared (``completed-within-due-date``,
    ``overdue-basis-arrived``, ``hold-released``, ``recovered``,
    ``due-date-arrived``)."""
    body: dict[str, Any] = {
        "id": str(item["id"]),
        "planId": str(item["plan_id"]),
        "jeopardy": False,
        "reason": reason,
    }
    _add_jeopardy_references(body, item)
    _add_capability_fields(body, item)
    return EventSpec(
        component=COMPONENT,
        event_type="PlanJeopardyClearedEvent",
        subject=str(item["id"]),
        event={"planItem": body},
        order_id=str(item["product_order_id"]),
    )


def _add_jeopardy_references(body: dict[str, Any], item: dict[str, Any]) -> None:
    """The add-four-date-model jeopardy payload fields: the product order
    item join key, the requested-date alias and the SLA basis date."""
    if item.get("product_order_item_id") is not None:
        body["productOrderItemId"] = str(item["product_order_item_id"])
    due_date = _isoformat(item.get("due_date"))
    if due_date is not None:
        body["dueDate"] = due_date
    sla_basis_date = _isoformat(item.get("sla_basis_date"))
    if sla_basis_date is not None:
        body["slaBasisDate"] = sla_basis_date


def item_date_change_spec(item: dict[str, Any]) -> EventSpec:
    """``PlanItemDateChangeEvent`` — one per plan item whose requested,
    committed, forecast or actual date changed (subject the item id;
    asyncapi › PlanItemDateChangeEventBody). The payload carries the
    post-change values of the four dates, the SLA basis date and source and
    the derived status; null means the date is unset."""
    body: dict[str, Any] = {
        "id": str(item["id"]),
        "planId": str(item["plan_id"]),
    }
    if item.get("product_order_item_id") is not None:
        body["productOrderItemId"] = str(item["product_order_item_id"])
    if item.get("site_id") is not None:
        body["siteId"] = str(item["site_id"])
    body["requestedDate"] = _isoformat(item.get("requested_date"))
    body["committedDate"] = _isoformat(item.get("committed_date"))
    body["forecastDate"] = _isoformat(item.get("forecast_date"))
    body["actualDate"] = _isoformat(item.get("actual_date"))
    body["slaBasisDate"] = _isoformat(item.get("sla_basis_date"))
    body["slaBasisSource"] = _optional_str(item.get("sla_basis_source"))
    body["derivedStatus"] = _optional_str(item.get("derived_status"))
    return EventSpec(
        component=COMPONENT,
        event_type="PlanItemDateChangeEvent",
        subject=str(item["id"]),
        event={"planItem": body},
        order_id=str(item["product_order_id"]),
    )


def _item_at_risk_body(
    item: dict[str, Any], *, reason: str, at_risk: bool
) -> dict[str, Any]:
    """The ``PlanItemAtRiskEventBody`` planItem object shared by the raised
    and cleared builders (asyncapi › PlanItemAtRiskEventBody)."""
    body: dict[str, Any] = {
        "id": str(item["id"]),
        "planId": str(item["plan_id"]),
        "atRisk": at_risk,
        "reason": reason,
    }
    if item.get("product_order_item_id") is not None:
        body["productOrderItemId"] = str(item["product_order_item_id"])
    if item.get("site_id") is not None:
        body["siteId"] = str(item["site_id"])
    body["forecastDate"] = _isoformat(item.get("forecast_date"))
    body["slaBasisDate"] = _isoformat(item.get("sla_basis_date"))
    if item.get("derived_status") is not None:
        body["derivedStatus"] = str(item["derived_status"])
    return body


def item_at_risk_raised_spec(item: dict[str, Any], *, reason: str) -> EventSpec:
    """``PlanItemAtRiskRaisedEvent`` — one At-Risk raise (subject the item
    id; asyncapi › PlanItemAtRiskEventBody): the forecast is past the SLA
    basis (or within the configured at-risk window) while incomplete. The
    reason vocabulary is ``forecast-past-basis``, ``forecast-within-window``
    and ``window-reconfigured``."""
    return EventSpec(
        component=COMPONENT,
        event_type="PlanItemAtRiskRaisedEvent",
        subject=str(item["id"]),
        event={"planItem": _item_at_risk_body(item, reason=reason, at_risk=True)},
        order_id=str(item["product_order_id"]),
    )


def item_at_risk_cleared_spec(item: dict[str, Any], *, reason: str) -> EventSpec:
    """``PlanItemAtRiskClearedEvent`` — one At-Risk clear (subject the item
    id; asyncapi › PlanItemAtRiskEventBody): the committed date was extended
    (``committed-date-extended``), the SLA basis date arrived
    (``basis-arrived-overdue``), the item completed (``completed``) or left a
    final state (``not-applicable``)."""
    return EventSpec(
        component=COMPONENT,
        event_type="PlanItemAtRiskClearedEvent",
        subject=str(item["id"]),
        event={"planItem": _item_at_risk_body(item, reason=reason, at_risk=False)},
        order_id=str(item["product_order_id"]),
    )


def milestone_reached_spec(item: dict[str, Any]) -> EventSpec:
    """``PlanMilestoneReachedEvent`` — exactly one per completed **named**
    (milestone) step (D13/m-1104; asyncapi › PlanMilestoneReachedEventBody):
    the milestone is the step's ``name``, with the plan and order ids. The
    caller only reaches this builder when ``step_name`` is non-empty — see
    :func:`milestone_specs_for_completion`, which pins that rule."""
    return EventSpec(
        component=COMPONENT,
        event_type="PlanMilestoneReachedEvent",
        subject=str(item["id"]),
        event={
            "planItem": {
                "id": str(item["id"]),
                "planId": str(item["plan_id"]),
            },
            "milestone": {
                "name": str(item["step_name"]),
                "stepId": str(item["step_id"]),
            },
        },
        order_id=str(item["product_order_id"]),
    )


def milestone_specs_for_completion(item: dict[str, Any]) -> list[EventSpec]:
    """The D13/m-1104 milestone rule as a pure function: an item whose step
    carries a **non-empty** ``name`` is a milestone step, and its completion
    publishes **exactly one** ``PlanMilestoneReachedEvent`` naming the
    milestone; an unnamed step publishes none. The item execution's
    ``complete-item`` step (6.7) writes the returned specs in the same
    transaction as the ``PlanItemStateChangeEvent(completed)`` row."""
    step_name = item.get("step_name")
    if not step_name or not str(step_name).strip():
        return []
    return [milestone_reached_spec(item)]


# --------------------------------------------------------------------------
# In-transaction outbox write
# --------------------------------------------------------------------------


def write_outbox(conn: Executor, spec: EventSpec, *, correlation_id: str) -> OutboxRow:
    """Build, guard (``assert_no_secrets`` on the FULL envelope — fail closed,
    TM-ORCH-11) and insert the outbox row **inside the caller's transaction**
    (the state change and the event row commit atomically or not at all).
    Publication is post-commit (:func:`publish_rows`); the sweeper republishes
    anything unpublished."""
    return _writer.write(conn, spec, correlation_id=correlation_id)


# --------------------------------------------------------------------------
# Post-commit publication (failure absorbed)
# --------------------------------------------------------------------------


def publish_rows(
    rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None
) -> None:
    """Publish the committed rows after the transaction; never raise.

    On success each row is marked published with a conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row
    stays unpublished and the outbox sweeper recovers it; the request is
    unaffected (the state change already committed). Publication is
    at-least-once; consumers dedupe on ``eventId`` (== envelope ``id`` ==
    outbox row id)."""
    OUTBOX.publish(rows, provider=provider)
