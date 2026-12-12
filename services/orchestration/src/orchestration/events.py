"""EventSpec construction and publish ordering for the seven
``galaxy.orchestration.*`` event types (D12/D13).

``source = urn:galaxy:orchestration``, subject = the affected resource id,
extensions ``correlationid`` **and** ``orderid`` always, ``data.eventId`` ==
envelope ``id``; the milestone rule (a named step publishes exactly one
``PlanMilestoneReachedEvent``). ``OutboxWriter(table="orchestration_outbox")``
inside the same transaction as every change, ``assert_no_secrets`` on every
envelope before the row write (TM-ORCH-11), post-commit
``HubPublisher.publish`` with absorbed failure.

**Scope of this slice (tasks 4.3/4.4):** the builders the plan builder and
the command handlers emit — ``OrchestrationPlanCreateEvent``,
``OrchestrationPlanStateChangeEvent`` and ``PlanItemStateChangeEvent`` — plus
the same-transaction outbox write helper. Task 5.1 completes the module (the
jeopardy raise/clear and milestone builders, the publish ordering and the
full envelope test suite).
"""

from __future__ import annotations

from typing import Any

from galaxy_common import EventSpec, Executor, OutboxRow, OutboxWriter
from orchestration import config

__all__ = [
    "COMPONENT",
    "OUTBOX_TABLE",
    "item_state_change_spec",
    "plan_create_spec",
    "plan_state_change_spec",
    "write_outbox",
]

#: The source component (``source = urn:galaxy:<component>``).
COMPONENT = "orchestration"

#: The component outbox table (derived from py-common's ``OUTBOX_DDL``).
OUTBOX_TABLE = "orchestration_outbox"

_writer = OutboxWriter(OUTBOX_TABLE)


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
    if item.get("site_id") is not None:
        body["siteId"] = str(item["site_id"])
    if past_ponr:
        body["pastPONR"] = True
    return EventSpec(
        component=COMPONENT,
        event_type="PlanItemStateChangeEvent",
        subject=str(item["id"]),
        event={"planItem": body},
        order_id=str(item["product_order_id"]),
    )


def write_outbox(conn: Executor, spec: EventSpec, *, correlation_id: str) -> OutboxRow:
    """Build, guard (``assert_no_secrets`` — fail closed, TM-ORCH-11) and
    insert the outbox row **inside the caller's transaction** (the state
    change and the event row commit atomically or not at all). Publication is
    post-commit; the sweeper republishes anything unpublished."""
    return _writer.write(conn, spec, correlation_id=correlation_id)
