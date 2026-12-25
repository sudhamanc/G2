"""The ``notifications-seed`` deploy-time CR function (task 6.3 — the six
seed rules per design › HLD Q4 resolution, ensure-by-natural-key).

The seed is **idempotent by construction**: the rule ``name`` unique index
**is** the idempotency key — ``INSERT ... ON CONFLICT (name) DO NOTHING``
semantics per rule (a re-run of the CR is a no-op). All six rules ship
enabled (spec › Seed rules cover the six notification categories; human
decision 2026-12-25 — the at-risk rule is enabled on
``PlanItemAtRiskRaisedEvent``).

The handler is the ``onEvent`` of a CDK ``custom-resources.Provider``
(the migrations/registration CR pattern): Create/Update → ensure the six
rules; Delete → no-op (the stack owns the data).
"""

from __future__ import annotations

from typing import Any

from galaxy_common.db import transaction

from notifications import deps, rules

__all__ = ["SEED_RULES", "ensure_seed", "lambda_handler"]

#: The six seed rules (design › HLD Q4 resolution; the contract's examples
#: pin the jeopardy and task-due payloads). Natural keys are stable — the
#: idempotent-seeding key.
SEED_RULES: list[dict[str, Any]] = [
    {
        "name": "jeopardy-project-pm",
        "category": "jeopardy",
        "trigger_kind": "event",
        "event_types": ["PlanJeopardyRaisedEvent"],
        "payload_filter": {},
        "sweep_window_days": None,
        "channels": ["in-app"],
        "recipient_specifiers": [{"kind": "projectPm"}],
        "severity": "warning",
        "in_app_title_template": "Jeopardy on order {{order.id}}",
        "in_app_body_template": "A plan item of order {{order.id}} is in jeopardy ({{event.time}}).",
        "email_subject_template": "Jeopardy on order {{order.id}}",
        "email_body_template": "Order {{order.id}}: a plan item is in jeopardy. Correlation {{correlation.id}}.",
        "enabled": True,
    },
    {
        "name": "milestone-reached-project-pm",
        "category": "milestone-reached",
        "trigger_kind": "event",
        "event_types": ["PlanMilestoneReachedEvent", "MilestoneStateChangeEvent"],
        "payload_filter": {},
        "sweep_window_days": None,
        "channels": ["in-app"],
        "recipient_specifiers": [{"kind": "projectPm"}],
        "severity": "info",
        "in_app_title_template": "Milestone reached on order {{order.id}}",
        "in_app_body_template": "A milestone of order {{order.id}} was reached ({{event.time}}).",
        "email_subject_template": "Milestone reached on order {{order.id}}",
        "email_body_template": "Order {{order.id}}: a milestone was reached.",
        "enabled": True,
    },
    {
        "name": "po-sent-order-operations",
        "category": "po-sent",
        "trigger_kind": "event",
        "event_types": ["ProductOrderCreateEvent", "ProductOrderStateChangeEvent"],
        # L4 — the filter restricts: only the accepted-from-CPQ state fires.
        "payload_filter": {"event.productOrder.state": ["acknowledged"]},
        "sweep_window_days": None,
        "channels": ["in-app", "email"],
        # The delivered TMF role name (identity-access seed; exact match).
        "recipient_specifiers": [{"kind": "role", "value": "orderOperations"}],
        "severity": "info",
        "in_app_title_template": "Order {{order.id}} sent from CPQ",
        "in_app_body_template": "Product order {{order.id}} was accepted from CPQ ({{event.time}}).",
        "email_subject_template": "Order {{order.id}} accepted from CPQ",
        "email_body_template": "Product order {{order.id}} was accepted from CPQ. Correlation {{correlation.id}}.",
        "enabled": True,
    },
    {
        "name": "task-due-owner",
        "category": "task-due",
        "trigger_kind": "sweep",
        "event_types": [],
        "payload_filter": {},
        "sweep_window_days": 3,
        # RC-N3: the taskOwner specifier resolves from the task record's
        # owner field only (no extra call — design › Integration), so it
        # never carries an email address; an email channel here could never
        # fire (no email row, no delivery record). In-app only.
        "channels": ["in-app"],
        "recipient_specifiers": [{"kind": "taskOwner"}],
        "severity": "info",
        "in_app_title_template": "Task due: {{task.title}}",
        "in_app_body_template": "Task {{task.title}} ({{task.id}}) is due on {{task.dueDate}}.",
        "email_subject_template": "Task due: {{task.title}}",
        "email_body_template": "Task {{task.title}} is due on {{task.dueDate}}.",
        "enabled": True,
    },
    {
        "name": "task-overdue-owner",
        "category": "overdue",
        "trigger_kind": "sweep",
        "event_types": [],
        "payload_filter": {},
        "sweep_window_days": None,
        # RC-N3: in-app only — the taskOwner specifier never carries an
        # email address (see task-due-owner).
        "channels": ["in-app"],
        "recipient_specifiers": [{"kind": "taskOwner"}],
        "severity": "warning",
        "in_app_title_template": "Overdue task: {{task.title}}",
        "in_app_body_template": "Task {{task.title}} ({{task.id}}) was due on {{task.dueDate}} and is overdue.",
        "email_subject_template": "Overdue task: {{task.title}}",
        "email_body_template": "Task {{task.title}} was due on {{task.dueDate}} and is overdue.",
        "enabled": True,
    },
    {
        "name": "at-risk-placeholder",
        "category": "at-risk",
        "trigger_kind": "event",
        # Producer ownership stays with add-four-date-model; the name is kept
        # stable for idempotent seeding (the natural key).
        "event_types": ["PlanItemAtRiskRaisedEvent"],
        "payload_filter": {},
        "sweep_window_days": None,
        "channels": ["in-app"],
        "recipient_specifiers": [{"kind": "projectPm"}],
        "severity": "warning",
        "in_app_title_template": "At-risk item on order {{order.id}}",
        "in_app_body_template": "A plan item of order {{order.id}} is at risk ({{event.time}}).",
        "email_subject_template": "At-risk item on order {{order.id}}",
        "email_body_template": "Order {{order.id}}: a plan item is at risk.",
        # Seeded ENABLED on PlanItemAtRiskRaisedEvent (human decision
        # 2026-12-25) — the enabled consumption path ships now.
        "enabled": True,
    },
]


def ensure_seed() -> dict[str, bool]:
    """Ensure the six seed rules; returns ``{name: inserted}`` (a re-run is
    all-False — the no-op)."""

    def work(conn: Any) -> dict[str, bool]:
        return rules.ensure_seed_rules(conn, SEED_RULES)

    return transaction(work, provider=deps.get_provider())


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The Provider ``onEvent`` handler. Returns ``{PhysicalResourceId, Data?}``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""
    if request_type == "Delete":
        # No-op: the stack owns the data (the teardown runbook covers it).
        return {"PhysicalResourceId": physical_id or "notifications-seed"}
    outcomes = ensure_seed()
    return {
        "PhysicalResourceId": physical_id or "notifications-seed",
        "Data": {"status": "seeded", "outcomes": outcomes, "rules": len(SEED_RULES)},
    }
