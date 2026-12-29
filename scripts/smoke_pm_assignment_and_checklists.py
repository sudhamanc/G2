#!/usr/bin/env python3
"""Dev smoke gate for add-pm-assignment-and-checklists (task 11.7, revised spec).

Covers every revised-spec leg against the deployed dev environment (operator
gate documented in task 13.4):

1. order -> queue: an accepted CPQ order for ``customer-a`` (no matching
   assignment rule) lands in the summary-only unassigned queue;
2. two-claim race: ``pm-1`` and ``pm-2`` claim the project concurrently —
   exactly one 200, one 409 ``AlreadyClaimed``;
3. recall delivers ``ProjectTaskAssignmentChangeEvent`` (owner null, status
   open) on the project channel; the paired ``ProjectTaskStateChangeEvent``
   is best-effort per m-3409 (required when it arrives, not failed when the
   bridge batch split drops it);
4. follow-ups show projects + tasks only (no ``checklistItems``);
5. readiness gate: 409 ``OpenMandatoryChecklistItems`` naming the open items,
   then 200 ready once the mandatory handoff items are complete;
6. closure refusal order: ``NoClosureChecklist`` (no closure checklist),
   ``MissingCustomerAcceptance`` (items complete, no acceptance record),
   ``OpenMandatoryClosureItems`` (open mandatory closure items naming them);
7. acceptance capture immutable: second capture, PATCH and DELETE are 409
   ``ImmutableRecord``; the record stays retrievable unchanged after closure;
8. overdue scoping per role: PM owned projects, PGM supervised union, admin and
   ``internalReadOnly`` see all;
9. read-only refusal: ``internalReadOnly`` is refused every mutation and the
   unassigned queue, while retaining read-all overdue access;
10. AppSync own-channel works and cross-user subscription is refused.

Usage
-----
    python scripts/smoke_pm_assignment_and_checklists.py --self-check
    AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_pm_assignment_and_checklists.py \
        --api-url https://<pm-api>/tmf-api/projectManagement/v5 \
        --events-url wss://<api-id>.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime \
        --admin-token "$ADMIN" --pm1-token "$PM1" --pm2-token "$PM2" \
        --pgm-token "$PGM" --readonly-token "$RO"

Tokens are optional; when omitted they are obtained by programmatic sign-in of
the seeded demo users (passwords read from Secrets Manager at run time). The
``--self-check`` runs the same legs against an in-process fake API (no network,
no AWS) and proves every leg including the AppSync authorization rules.

Exit codes: 0 = every check passed; 1 = a check failed; 2 = usage/config error.
The live dev run is the human-approved operator gate (no executable deploy
task); this script never deploys or destroys anything.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
REGION = os.environ.get("AWS_REGION", "us-east-2")

PM_STACK = "Galaxy-dev-ProjectManagement"
IDENTITY_STACK = "Galaxy-dev-Identity"
IDENTITY_ACCESS_STACK = "Galaxy-dev-IdentityAccess"
CPQ_SIMULATOR_STACK = "Galaxy-dev-CpqSimulator"
PRODUCT_ORDERING_STACK = "Galaxy-dev-ProductOrdering"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

PM_BASE_PATH = "/tmf-api/projectManagement/v5"
CPQ_SIM_PATH = "/_sim/cpq"
PRODUCT_ORDERING_BASE_PATH = "/tmf-api/productOrderingManagement/v5"
FRESH_PROJECT_NAME = "Smoke race and checklist project"

ADMIN_SECRET = "galaxy/dev/identity/admin-user-password"
FIXTURE_SECRET = "galaxy/dev/identity/fixture-{username}-password"

CUSTOMER_ACCEPTANCE_KEY = "customerAcceptance"

#: The delivered demo users the smoke signs in as (fixture seeds m-2705 + the
#: demo users provisioned by the 11.7 seed script).
LIVE_USERS: dict[str, dict[str, str]] = {
    "admin": {"username": "galaxy-admin", "secret": ADMIN_SECRET},
    "pm1": {"username": "pm-1", "secret": FIXTURE_SECRET.format(username="pm-1")},
    "pm2": {"username": "pm-2", "secret": FIXTURE_SECRET.format(username="pm-2")},
    "pgm": {"username": "pgm-1", "secret": FIXTURE_SECRET.format(username="pgm-1")},
    "readonly": {
        "username": "internal-ro-1",
        "secret": FIXTURE_SECRET.format(username="internal-ro-1"),
    },
}

#: Event type suffixes the smoke asserts on the channels.
EVENT_TASK_ASSIGNMENT = "galaxy.project-management.ProjectTaskAssignmentChangeEvent"
EVENT_TASK_STATE = "galaxy.project-management.ProjectTaskStateChangeEvent"
EVENT_PROJECT_ASSIGNMENT = (
    "galaxy.project-management.CustomerProjectAssignmentChangeEvent"
)
EVENT_CHECKLIST_STATE = "galaxy.project-management.ProjectChecklistStateChangeEvent"


class SmokeError(Exception):
    """A smoke leg failed or a precondition is missing."""


class ConfigError(Exception):
    """Usage/configuration error (exit 2)."""


def _new_idem(prefix: str) -> str:
    return f"smoke-{prefix}-{uuid.uuid4()}"


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


def _query_first(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def _events_from_data_frame(frame: Any) -> list[dict[str, Any]]:
    """Normalize an AppSync Events data frame's ``event`` field to event dicts.

    The live endpoint delivers ``event`` as a JSON string holding one JSON
    object (or a JSON array of events); the documented form is an array of
    JSON strings. Accept both plus an array of objects defensively and ignore
    items that are not event objects (DEPLOY-07)."""
    if not isinstance(frame, dict):
        return []
    raw_events = frame.get("event")
    items: list[Any]
    if isinstance(raw_events, str):
        try:
            decoded = json.loads(raw_events)
        except json.JSONDecodeError:
            return []
        if isinstance(decoded, list):
            items = decoded
        elif isinstance(decoded, dict):
            items = [decoded]
        else:
            items = []
    elif isinstance(raw_events, list):
        items = raw_events
    else:
        return []
    events: list[dict[str, Any]] = []
    for item in items:
        event: Any = item
        if isinstance(event, str):
            try:
                event = json.loads(event)
            except json.JSONDecodeError:
                continue
        if isinstance(event, dict):
            events.append(event)
    return events


# ---------------------------------------------------------------------------
# Transport seam (live HTTP / in-process fake)
# ---------------------------------------------------------------------------


class Subscription(Protocol):
    accepted: bool
    events: list[dict[str, Any]]
    refused_reason: str

    def wait_until(
        self, predicate: Callable[[list[dict[str, Any]]], bool], timeout_s: float
    ) -> bool: ...

    def close(self) -> None: ...


class SmokeApi(Protocol):
    is_live: bool

    def request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]: ...

    def actor_sub(self, token: str) -> str: ...

    def begin_order_intake(self, token: str) -> str | None: ...

    def restore_order_intake(
        self, token: str, prior_target_url: str | None
    ) -> None: ...

    def submit_cpq_order(self, token: str) -> tuple[int, Any]: ...

    def read_product_order(self, token: str, order_id: str) -> tuple[int, Any]: ...

    def accept_order(self, token: str) -> str: ...

    def subscribe(self, token: str, channel: str) -> Subscription: ...

    def prepare_missing_acceptance_project(self, token: str, name: str) -> str: ...


# ---------------------------------------------------------------------------
# Fake API (self-check)
# ---------------------------------------------------------------------------


class FakeSubscription:
    def __init__(self, accepted: bool, refused_reason: str = "") -> None:
        self.accepted = accepted
        self.refused_reason = refused_reason
        self.events: list[dict[str, Any]] = []
        self.frames: list[dict[str, Any]] = []
        self.closed = False

    def deliver(self, event: dict[str, Any], *, frame_form: str = "string") -> None:
        if frame_form == "list":
            frame = {
                "type": "data",
                "id": "fake-sub",
                "event": [json.dumps(event)],
            }
        else:
            frame = {"type": "data", "id": "fake-sub", "event": json.dumps(event)}
        self.frames.append(frame)
        self.events.extend(_events_from_data_frame(frame))

    def wait_until(
        self, predicate: Callable[[list[dict[str, Any]]], bool], timeout_s: float
    ) -> bool:
        del timeout_s
        return self.accepted and predicate(self.events)

    def close(self) -> None:
        self.closed = True


class FakeSmokeApi:
    """In-process fake of the project-management API + AppSync subscription
    authorization used by the smoke legs (no network, no AWS). Implements the
    revised-spec semantics: queue summary shape, claim race, recall assignment
    event (state best-effort), follow-ups without checklist items, readiness gate, closure gate
    order, immutable acceptance, per-role overdue scoping, read-only refusal
    and own-channel/cross-user subscription checks."""

    is_live = False

    def __init__(self) -> None:
        self.tokens: dict[str, dict[str, Any]] = {
            "tok-admin": {"sub": "sub-admin", "roles": {"admin"}, "customers": set()},
            "tok-pm1": {
                "sub": "sub-pm-1",
                "roles": {"customerProjectManager"},
                "customers": {"customer-a"},
            },
            "tok-pm2": {
                "sub": "sub-pm-2",
                "roles": {"customerProjectManager"},
                "customers": {"customer-a", "customer-b"},
            },
            "tok-pgm": {
                "sub": "sub-pgm-1",
                "roles": {"programManager"},
                "customers": {"customer-a", "customer-b"},
                "supervised": {"sub-pm-1", "sub-pm-2"},
            },
            "tok-ro": {
                "sub": "sub-internal-ro-1",
                "roles": {"internalReadOnly"},
                "customers": set(),
            },
        }
        self.users: dict[str, dict[str, Any]] = {
            "sub-admin": {"id": "sub-admin", "status": "active"},
            "sub-pm-1": {"id": "sub-pm-1", "status": "active"},
            "sub-pm-2": {"id": "sub-pm-2", "status": "active"},
            "sub-pgm-1": {"id": "sub-pgm-1", "status": "active"},
            "sub-internal-ro-1": {"id": "sub-internal-ro-1", "status": "active"},
            "sub-pm-deactivated": {"id": "sub-pm-deactivated", "status": "disabled"},
        }
        self.templates: dict[str, dict[str, Any]] = {}
        self._init_templates()
        self.rules: list[dict[str, Any]] = [
            {
                "id": "rule-10",
                "priority": 10,
                "customerExternalId": "customer-b",
                "targetUserId": "sub-pm-2",
                "active": True,
            },
            {
                "id": "rule-20",
                "priority": 20,
                "customerExternalId": "customer-fail-safe-deactivated",
                "targetUserId": "sub-pm-deactivated",
                "active": True,
            },
            {
                "id": "rule-30",
                "priority": 30,
                "customerExternalId": "customer-fail-safe-uncovered",
                "targetUserId": "sub-pm-1",
                "active": True,
            },
        ]
        self.projects: dict[str, dict[str, Any]] = {}
        self.checklists: dict[str, dict[str, Any]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.acceptances: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.subscribers: dict[str, list[FakeSubscription]] = {}
        self.sequence = 0
        self.initial_cpq_target_url = "https://order-intake-stub.example.test"
        self.product_ordering_url = "https://product-ordering.example.test"
        self.cpq_config: dict[str, Any] = {"targetUrl": self.initial_cpq_target_url}
        self.cpq_config_puts: list[dict[str, Any]] = []
        self.cpq_submissions = 0
        self.product_orders: dict[str, dict[str, Any]] = {}
        self.last_submission: dict[str, Any] = {}
        self.order_projects: dict[str, str] = {}
        self.order_wait_seconds = 0.5
        self.order_poll_seconds = 0.05
        self.next_submission_override: tuple[int, Any] | None = None
        self.inject_unrelated_customer_a_project = False
        self.emit_recall_state_event = True
        self.appsync_frame_form = "string"

    def _init_templates(self) -> None:
        handoff: dict[str, Any] = {
            "kind": "handoff",
            "name": "Galaxy demo handoff",
            "priority": 1,
            "active": True,
            "items": [
                {"label": "Confirm access windows", "mandatory": True},
                {"label": "Collect final drawings", "mandatory": False},
                {"label": "Sign off site survey", "mandatory": True},
            ],
        }
        closure: dict[str, Any] = {
            "kind": "closure",
            "name": "Galaxy demo closure",
            "priority": 1,
            "active": True,
            "items": [
                {
                    "label": "Customer acceptance",
                    "mandatory": True,
                    "itemKey": CUSTOMER_ACCEPTANCE_KEY,
                },
                {"label": "Supplier invoice clearance", "mandatory": True},
                {"label": "Final drawings", "mandatory": False},
                {"label": "Delivery report", "mandatory": False},
            ],
        }
        for payload in (handoff, closure):
            template_id = f"tpl-{payload['kind']}"
            self.templates[template_id] = {
                "id": template_id,
                "kind": payload["kind"],
                "name": payload["name"],
                "priority": payload["priority"],
                "active": payload["active"],
                "items": [dict(item) for item in payload["items"]],
            }

    # -- token / actor helpers -------------------------------------------

    def _actor(self, token: str | None) -> dict[str, Any] | None:
        return self.tokens.get(token or "")

    def actor_sub(self, token: str) -> str:
        actor = self._actor(token)
        if actor is None:
            raise SmokeError("unknown token")
        return str(actor["sub"])

    def _auth_error(
        self, status: int, reason: str, message: str = ""
    ) -> tuple[int, Any]:
        body: dict[str, Any] = {"code": str(status), "reason": reason}
        if message:
            body["message"] = message
        return status, body

    def _is_admin(self, actor: dict[str, Any]) -> bool:
        return bool("admin" in actor["roles"])

    def _is_readonly(self, actor: dict[str, Any]) -> bool:
        return bool(actor["roles"] == {"internalReadOnly"})

    def _is_pm(self, actor: dict[str, Any]) -> bool:
        return bool(
            "customerProjectManager" in actor["roles"]
            and self.users.get(actor["sub"], {}).get("status") == "active"
        )

    def _covers(self, actor: dict[str, Any], customer: str) -> bool:
        return bool(customer in (actor.get("customers") or set()))

    def _can_read_project(self, actor: dict[str, Any], project: dict[str, Any]) -> bool:
        if self._is_admin(actor) or self._is_readonly(actor):
            return True
        return self._covers(actor, str(project["customerExternalId"]))

    def _can_manage_project(
        self, actor: dict[str, Any], project: dict[str, Any]
    ) -> bool:
        if self._is_admin(actor):
            return True
        owner = project.get("ownerUserId")
        if owner is None:
            return self._covers(
                actor, str(project["customerExternalId"])
            ) and self._is_pm(actor)
        if owner == actor["sub"] and self._is_pm(actor):
            return True
        if "programManager" in actor["roles"]:
            return owner in actor.get("supervised", set())
        return False

    def _project_resource(self, project: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": project["id"],
            "href": f"{PM_BASE_PATH}/customerProject/{project['id']}",
            "@type": "CustomerProject",
            "name": project["name"],
            "customerExternalId": project["customerExternalId"],
            "state": project["state"],
            "source": project.get("source", "manual"),
            "ownerUserId": project.get("ownerUserId"),
            "executionReadiness": project.get("executionReadiness", "pending"),
            "createdDate": project.get("createdDate"),
            "lastUpdated": project.get("lastUpdated"),
        }

    def _task_resource(self, task: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": task["id"],
            "href": f"{PM_BASE_PATH}/projectTask/{task['id']}",
            "@type": "ProjectTask",
            "customerProjectId": task["customerProjectId"],
            "title": task["title"],
            "owner": task.get("owner"),
            "status": task["status"],
            "dueDate": task.get("dueDate"),
            "transitions": task.get("transitions", []),
            "createdDate": task.get("createdDate"),
            "lastUpdated": task.get("lastUpdated"),
        }

    def _item_resource(self, item: dict[str, Any]) -> dict[str, Any]:
        resource = {
            "id": item["id"],
            "href": f"{PM_BASE_PATH}/projectChecklistItem/{item['id']}",
            "@type": "ProjectChecklistItem",
            "projectChecklistId": item["projectChecklistId"],
            "label": item["label"],
            "mandatory": item["mandatory"],
            "state": item["state"],
        }
        if item.get("itemKey"):
            resource["itemKey"] = item["itemKey"]
        if item.get("completedByUserId"):
            resource["completedByUserId"] = item["completedByUserId"]
        if item.get("completedAt"):
            resource["completedAt"] = item["completedAt"]
        return resource

    def _acceptance_resource(self, acceptance: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": acceptance["id"],
            "href": f"{PM_BASE_PATH}/projectAcceptance/{acceptance['id']}",
            "@type": "ProjectAcceptance",
            "customerProjectId": acceptance["customerProjectId"],
            "acceptedByUserId": acceptance["acceptedByUserId"],
            "acceptedAt": acceptance["acceptedAt"],
            "evidenceReference": acceptance.get("evidenceReference"),
        }

    def _template_resource(self, template: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": template["id"],
            "href": f"{PM_BASE_PATH}/projectChecklistTemplate/{template['id']}",
            "@type": "ProjectChecklistTemplate",
            "kind": template["kind"],
            "name": template["name"],
            "priority": template["priority"],
            "active": template["active"],
            "items": [
                {
                    "id": f"ti-{template['id']}-{index}",
                    "label": item["label"],
                    "mandatory": item["mandatory"],
                    **({"itemKey": item["itemKey"]} if item.get("itemKey") else {}),
                }
                for index, item in enumerate(template["items"])
            ],
        }

    def _emit(self, channel: str, event: dict[str, Any]) -> None:
        for subscription in self.subscribers.get(channel, []):
            if subscription.accepted:
                subscription.deliver(event, frame_form=self.appsync_frame_form)

    def _emit_assignment_event(
        self,
        project: dict[str, Any],
        *,
        previous_owner: str | None,
        owner: str,
        actor_sub: str,
        mode: str,
    ) -> None:
        event = {
            "type": EVENT_PROJECT_ASSIGNMENT,
            "source": "project-management",
            "subject": project["id"],
            "data": {
                "customerProjectId": project["id"],
                "customerExternalId": project["customerExternalId"],
                "previousOwnerUserId": previous_owner,
                "ownerUserId": owner,
                "actor": actor_sub,
                "mode": mode,
            },
        }
        self._emit(f"/projects/{project['id']}", event)
        for user_sub in {previous_owner, owner} - {None}:
            self._emit(f"/users/{user_sub}/followups", event)

    def _emit_task_assignment_event(
        self,
        task: dict[str, Any],
        project: dict[str, Any],
        *,
        previous_owner: str | None,
        owner: str | None,
        status: str,
        action: str,
        actor_sub: str,
    ) -> None:
        event = {
            "type": EVENT_TASK_ASSIGNMENT,
            "source": "project-management",
            "subject": task["id"],
            "data": {
                "taskId": task["id"],
                "customerProjectId": project["id"],
                "previousOwnerUserId": previous_owner,
                "ownerUserId": owner,
                "status": status,
                "action": action,
                "actor": actor_sub,
            },
        }
        self._emit(f"/projects/{project['id']}", event)
        for user_sub in {previous_owner, owner} - {None}:
            self._emit(f"/users/{user_sub}/followups", event)

    def _emit_task_state_event(
        self, task: dict[str, Any], project: dict[str, Any], *, status: str
    ) -> None:
        event = {
            "type": EVENT_TASK_STATE,
            "source": "project-management",
            "subject": task["id"],
            "data": {"taskId": task["id"], "status": status},
        }
        self._emit(f"/projects/{project['id']}", event)

    # -- project creation / templates / rules ----------------------------

    def _instantiate_checklists(self, project: dict[str, Any]) -> None:
        for kind in ("handoff", "closure"):
            active = [
                template
                for template in self.templates.values()
                if template["kind"] == kind and template["active"] is True
            ]
            if not active:
                continue
            template = min(active, key=lambda tpl: tpl["priority"])
            checklist_id = str(uuid.uuid4())
            self.checklists[checklist_id] = {
                "id": checklist_id,
                "customerProjectId": project["id"],
                "kind": kind,
                "templateId": template["id"],
                "createdDate": _iso_now(),
            }
            for item in template["items"]:
                item_id = str(uuid.uuid4())
                self.items[item_id] = {
                    "id": item_id,
                    "projectChecklistId": checklist_id,
                    "label": item["label"],
                    "mandatory": bool(item.get("mandatory", False)),
                    "itemKey": item.get("itemKey"),
                    "state": "open",
                }

    def _apply_rules(self, project: dict[str, Any]) -> None:
        active = sorted(
            (rule for rule in self.rules if rule["active"]), key=lambda r: r["priority"]
        )
        for rule in active:
            if rule["customerExternalId"] != project["customerExternalId"]:
                continue
            target = rule["targetUserId"]
            target_actor = next(
                (actor for actor in self.tokens.values() if actor["sub"] == target),
                None,
            )
            if (
                target_actor is not None
                and self._is_pm(target_actor)
                and self._covers(target_actor, project["customerExternalId"])
            ):
                project["ownerUserId"] = target
                self._emit_assignment_event(
                    project,
                    previous_owner=None,
                    owner=target,
                    actor_sub=target,
                    mode="rule",
                )
            return

    def _create_project(
        self,
        *,
        customer: str,
        name: str,
        description: str | None = None,
        source: str = "manual",
        instantiate: bool = True,
    ) -> dict[str, Any]:
        project_id = str(uuid.uuid4())
        now = _iso_now()
        project = {
            "id": project_id,
            "name": name,
            "description": description,
            "customerExternalId": customer,
            "state": "active",
            "source": source,
            "ownerUserId": None,
            "executionReadiness": "pending",
            "createdDate": now,
            "lastUpdated": now,
        }
        self.projects[project_id] = project
        if instantiate:
            self._instantiate_checklists(project)
            self._apply_rules(project)
        return project

    def _closure_items(
        self, project_id: str
    ) -> tuple[str | None, list[dict[str, Any]]]:
        for checklist in self.checklists.values():
            if (
                checklist["customerProjectId"] == project_id
                and checklist["kind"] == "closure"
            ):
                items = [
                    item
                    for item in self.items.values()
                    if item["projectChecklistId"] == checklist["id"]
                ]
                return checklist["id"], items
        return None, []

    def _handoff_items(self, project_id: str) -> list[dict[str, Any]]:
        for checklist in self.checklists.values():
            if (
                checklist["customerProjectId"] == project_id
                and checklist["kind"] == "handoff"
            ):
                return [
                    item
                    for item in self.items.values()
                    if item["projectChecklistId"] == checklist["id"]
                ]
        return []

    def _acceptance_for_project(self, project_id: str) -> dict[str, Any] | None:
        for acceptance in self.acceptances.values():
            if acceptance["customerProjectId"] == project_id:
                return acceptance
        return None

    def _open_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {"id": item["id"], "label": item["label"], "mandatory": item["mandatory"]}
            for item in items
            if item["mandatory"] and item["state"] == "open"
        ]

    # -- control methods (fake-only) -------------------------------------

    def seed_orderfeed_project(
        self, customer: str = "customer-a", *, instantiate: bool = True
    ) -> str:
        """Seed one pre-existing active unassigned ``orderFeed`` project (the
        order-feed find-or-create target) and return its id. ``instantiate=False``
        models a legacy project created before this change (no checklists)."""
        project = self._create_project(
            customer=customer,
            name="Existing order-feed project",
            source="orderFeed",
            instantiate=instantiate,
        )
        return str(project["id"])

    def begin_order_intake(self, token: str) -> str | None:
        actor = self._actor(token)
        if actor is None or not self._is_admin(actor):
            raise SmokeError("begin_order_intake requires the admin token")
        prior = self.cpq_config.get("targetUrl")
        prior_target = str(prior) if isinstance(prior, str) and prior else None
        self.cpq_config_puts.append({"targetUrl": self.product_ordering_url})
        self.cpq_config["targetUrl"] = self.product_ordering_url
        return prior_target

    def restore_order_intake(self, token: str, prior_target_url: str | None) -> None:
        actor = self._actor(token)
        if actor is None or not self._is_admin(actor):
            raise SmokeError("restore_order_intake requires the admin token")
        if self.cpq_config.get("targetUrl") != self.product_ordering_url:
            raise SmokeError(
                "fake CPQ config was not pointed at ProductOrdering before restore"
            )
        self.cpq_config_puts.append({"targetUrl": prior_target_url})
        self.cpq_config["targetUrl"] = prior_target_url

    def _find_active_orderfeed(self, customer: str) -> dict[str, Any] | None:
        for project in self.projects.values():
            if (
                project["customerExternalId"] == customer
                and project.get("source") == "orderFeed"
                and project["state"] == "active"
            ):
                return project
        return None

    def submit_cpq_order(self, token: str) -> tuple[int, Any]:
        actor = self._actor(token)
        if actor is None or not self._is_admin(actor):
            raise SmokeError("submit_cpq_order requires the admin token")
        if self.cpq_config.get("targetUrl") != self.product_ordering_url:
            raise SmokeError(
                "CPQ simulator targetUrl is not pointing at ProductOrdering before "
                "the order submission"
            )
        if self.next_submission_override is not None:
            return self.next_submission_override
        if self.inject_unrelated_customer_a_project:
            self._create_project(
                customer="customer-a",
                name="Unrelated customer-a queue project",
                source="manual",
            )
        self.cpq_submissions += 1
        order_id = f"fake-order-{self.cpq_submissions}"
        self.product_orders[order_id] = {"id": order_id, "state": "acknowledged"}
        self.last_submission = {
            "status": "completed",
            "responseStatus": 201,
            "orderId": order_id,
        }
        # The projection's find-or-create (repository.py
        # find_or_create_orderfeed_project): reuse the customer's active
        # orderFeed project; create one (unassigned, in the queue) only when
        # none exists.
        project = self._find_active_orderfeed("customer-a")
        if project is None:
            project = self._create_project(
                customer="customer-a",
                name="Customer project customer-a",
                source="orderFeed",
            )
        self.order_projects[order_id] = str(project["id"])
        return 201, dict(self.last_submission)

    def read_product_order(self, token: str, order_id: str) -> tuple[int, Any]:
        actor = self._actor(token)
        if actor is None:
            return self._auth_error(401, "Unauthorized")
        order = self.product_orders.get(order_id)
        if order is None:
            return self._auth_error(404, "NotFound")
        return 200, dict(order)

    def accept_order(self, token: str) -> str:
        return _accept_order(self, token)

    def prepare_missing_acceptance_project(self, token: str, name: str) -> str:
        actor = self._actor(token)
        if actor is None or not self._is_admin(actor):
            raise SmokeError("prepare_missing_acceptance_project requires admin")
        project = self._create_project(customer="customer-a", name=name)
        checklist_id = str(uuid.uuid4())
        self.checklists[checklist_id] = {
            "id": checklist_id,
            "customerProjectId": project["id"],
            "kind": "closure",
            "templateId": None,
            "createdDate": _iso_now(),
        }
        item_id = str(uuid.uuid4())
        self.items[item_id] = {
            "id": item_id,
            "projectChecklistId": checklist_id,
            "label": "Supplier invoice clearance",
            "mandatory": True,
            "itemKey": None,
            "state": "complete",
            "completedByUserId": "smoke-fixture",
            "completedAt": _iso_now(),
        }
        return str(project["id"])

    def subscribe(self, token: str, channel: str) -> FakeSubscription:
        actor = self._actor(token)
        if actor is None:
            return FakeSubscription(False, "unauthorized")
        if channel.startswith("/users/"):
            parts = [p for p in channel.split("/") if p]
            if len(parts) >= 3 and parts[0] == "users":
                user_id = parts[1]
                if actor["sub"] != user_id:
                    return FakeSubscription(False, "sub mismatch")
            else:
                return FakeSubscription(False, "invalid channel")
        elif channel.startswith("/projects/"):
            project_id = channel.split("/")[-1]
            project = self.projects.get(project_id)
            if project is None:
                return FakeSubscription(False, "unknown project")
            if not self._can_read_project(actor, project):
                return FakeSubscription(False, "customer not covered")
        else:
            return FakeSubscription(False, "invalid channel")
        subscription = FakeSubscription(True)
        self.subscribers.setdefault(channel, []).append(subscription)
        return subscription

    # -- Api protocol -----------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]:
        del idempotency_key
        parts = urllib.parse.urlsplit(path)
        segs = [s for s in parts.path.split("/") if s]
        query = urllib.parse.parse_qs(parts.query)
        project: dict[str, Any] | None
        template: dict[str, Any] | None
        task: dict[str, Any] | None
        acceptance: dict[str, Any] | None
        actor = self._actor(token)
        if actor is None:
            return self._auth_error(401, "Unauthorized", "missing or invalid token")

        # internalReadOnly: deny-by-absence on every mutation and the queue.
        if self._is_readonly(actor):
            if method in ("POST", "PATCH", "DELETE"):
                return self._auth_error(403, "Forbidden", "read-only caller")
            if segs == ["unassignedQueue"]:
                return self._auth_error(403, "Forbidden", "queue is not readable")

        # ---- queue ------------------------------------------------------
        if segs == ["unassignedQueue"] and method == "GET":
            if not (
                actor["roles"] & {"customerProjectManager", "programManager", "admin"}
            ):
                return self._auth_error(403, "Forbidden", "queue role required")
            entries = []
            for project in self.projects.values():
                if project.get("ownerUserId") is None and project["state"] == "active":
                    entries.append(
                        {
                            "id": project["id"],
                            "href": f"{PM_BASE_PATH}/customerProject/{project['id']}",
                            "@type": "UnassignedQueueEntry",
                            "name": project["name"],
                            "customerExternalId": project["customerExternalId"],
                            "state": project["state"],
                            "executionReadiness": project.get(
                                "executionReadiness", "pending"
                            ),
                            "createdDate": project.get("createdDate"),
                        }
                    )
            return 200, entries

        # ---- projects ---------------------------------------------------
        if segs == ["customerProject"] and method == "POST":
            payload = body or {}
            customer = str(payload.get("customerExternalId", ""))
            name = str(payload.get("name", ""))
            if not customer or not name:
                return self._auth_error(400, "InvalidInput")
            if not self._is_admin(actor) and not self._covers(actor, customer):
                return self._auth_error(403, "Forbidden")
            project = self._create_project(
                customer=customer,
                name=name,
                description=payload.get("description"),
            )
            return 201, self._project_resource(project)

        if len(segs) >= 2 and segs[0] == "customerProject":
            project = self.projects.get(segs[1])
            if project is None:
                return self._auth_error(404, "NotFound")
            if len(segs) == 2 and method == "GET":
                if not self._can_read_project(actor, project):
                    return self._auth_error(403, "Forbidden")
                return 200, self._project_resource(project)
            if len(segs) == 2 and method == "PATCH":
                return self._patch_project(actor, project, body or {})
            if len(segs) == 3 and method == "POST":
                action = segs[2]
                if action == "claim":
                    return self._claim_project(actor, project)
                if action == "assign":
                    return self._assign_project(
                        actor, project, body or {}, transfer=False
                    )
                if action == "transfer":
                    return self._assign_project(
                        actor, project, body or {}, transfer=True
                    )
                if action == "readyForExecution":
                    return self._ready_for_execution(actor, project)
                return self._auth_error(404, "NotFound")

        # ---- templates --------------------------------------------------
        if segs == ["projectChecklistTemplate"]:
            if method == "GET":
                if not (actor["roles"] & {"admin", "programManager"}):
                    return self._auth_error(403, "Forbidden")
                kind = _query_first(query, "kind")
                templates = [
                    self._template_resource(tpl)
                    for tpl in self.templates.values()
                    if kind is None or tpl["kind"] == kind
                ]
                return 200, templates
            if method == "POST":
                if not (actor["roles"] & {"admin", "programManager"}):
                    return self._auth_error(403, "Forbidden")
                payload = body or {}
                if payload.get("kind") not in ("handoff", "closure"):
                    return self._auth_error(400, "InvalidInput")
                if payload.get("kind") == "closure" and not any(
                    item.get("mandatory") is True
                    and item.get("itemKey") == CUSTOMER_ACCEPTANCE_KEY
                    for item in payload.get("items", [])
                ):
                    return self._auth_error(400, "ClosureAcceptanceItemRequired")
                template_id = str(uuid.uuid4())
                template = {
                    "id": template_id,
                    "kind": payload["kind"],
                    "name": payload.get("name"),
                    "priority": payload.get("priority", 0),
                    "active": payload.get("active", True),
                    "items": [dict(item) for item in payload.get("items", [])],
                }
                self.templates[template_id] = template
                return 201, self._template_resource(template)

        if (
            len(segs) == 2
            and segs[0] == "projectChecklistTemplate"
            and method == "PATCH"
        ):
            if not (actor["roles"] & {"admin", "programManager"}):
                return self._auth_error(403, "Forbidden")
            template = self.templates.get(segs[1])
            if template is None:
                return self._auth_error(404, "NotFound")
            payload = body or {}
            if "name" in payload:
                template["name"] = payload["name"]
            if "active" in payload:
                template["active"] = bool(payload["active"])
            return 200, self._template_resource(template)

        # ---- checklist reads -------------------------------------------
        if segs == ["projectChecklist"] and method == "GET":
            project_id = _query_first(query, "customerProjectId")
            project = self.projects.get(project_id or "")
            if project is None:
                return self._auth_error(404, "NotFound")
            if not self._can_read_project(actor, project):
                return self._auth_error(403, "Forbidden")
            kind = _query_first(query, "kind")
            result = [
                {
                    "id": checklist["id"],
                    "href": f"{PM_BASE_PATH}/projectChecklist/{checklist['id']}",
                    "@type": "ProjectChecklist",
                    "customerProjectId": checklist["customerProjectId"],
                    "kind": checklist["kind"],
                    "templateId": checklist.get("templateId"),
                    "createdDate": checklist.get("createdDate"),
                }
                for checklist in self.checklists.values()
                if checklist["customerProjectId"] == project_id
                and (kind is None or checklist["kind"] == kind)
            ]
            return 200, result

        if segs == ["projectChecklistItem"] and method == "GET":
            checklist_id = _query_first(query, "projectChecklistId")
            checklist = self.checklists.get(checklist_id or "")
            if checklist is None:
                return self._auth_error(404, "NotFound")
            project = self.projects.get(checklist["customerProjectId"])
            if project is None or not self._can_read_project(actor, project):
                return self._auth_error(403, "Forbidden")
            state = _query_first(query, "state")
            items = [
                self._item_resource(item)
                for item in self.items.values()
                if item["projectChecklistId"] == checklist_id
                and (state is None or item["state"] == state)
            ]
            return 200, items

        if (
            len(segs) == 3
            and segs[0] == "projectChecklistItem"
            and segs[2] == "complete"
            and method == "POST"
        ):
            return self._complete_item(actor, segs[1], body or {})

        # ---- acceptance -------------------------------------------------
        if segs == ["projectAcceptance"] and method == "GET":
            project_id = _query_first(query, "customerProjectId")
            if project_id is not None:
                project = self.projects.get(project_id)
                if project is None:
                    return self._auth_error(404, "NotFound")
                if not self._can_read_project(actor, project):
                    return self._auth_error(403, "Forbidden")
            records = [
                self._acceptance_resource(acc)
                for acc in self.acceptances.values()
                if project_id is None or acc["customerProjectId"] == project_id
            ]
            if project_id is None and not (
                self._is_admin(actor) or self._is_readonly(actor)
            ):
                return self._auth_error(403, "Forbidden")
            return 200, records

        if len(segs) == 2 and segs[0] == "projectAcceptance":
            acceptance = self.acceptances.get(segs[1])
            if acceptance is None:
                return self._auth_error(404, "NotFound")
            project = self.projects.get(acceptance["customerProjectId"])
            if project is None or not self._can_read_project(actor, project):
                return self._auth_error(403, "Forbidden")
            if method == "GET":
                return 200, self._acceptance_resource(acceptance)
            if method in ("PATCH", "DELETE"):
                return self._auth_error(
                    409,
                    "ImmutableRecord",
                    "The customer-acceptance record is immutable",
                )

        # ---- tasks ------------------------------------------------------
        if segs == ["projectTask"] and method == "POST":
            payload = body or {}
            project = self.projects.get(str(payload.get("customerProjectId", "")))
            if project is None:
                return self._auth_error(404, "NotFound")
            if not self._can_manage_project(actor, project):
                return self._auth_error(403, "Forbidden")
            if project["state"] == "closed":
                return self._auth_error(409, "ProjectClosed")
            title = str(payload.get("title", ""))
            if not title:
                return self._auth_error(400, "InvalidInput")
            status = str(payload.get("status") or "open")
            if status not in ("open", "inProgress", "completed"):
                return self._auth_error(400, "InvalidInput")
            owner = payload.get("owner")
            if owner is None:
                owner = project.get("ownerUserId")
            task_id = str(uuid.uuid4())
            task = {
                "id": task_id,
                "customerProjectId": project["id"],
                "title": title,
                "owner": owner,
                "status": status,
                "dueDate": payload.get("dueDate"),
                "transitions": [],
                "createdDate": _iso_now(),
                "lastUpdated": _iso_now(),
            }
            self.tasks[task_id] = task
            return 201, self._task_resource(task)

        if len(segs) >= 2 and segs[0] == "projectTask":
            task = self.tasks.get(segs[1])
            if task is None:
                return self._auth_error(404, "NotFound")
            project = self.projects.get(task["customerProjectId"])
            if project is None:
                return self._auth_error(404, "NotFound")
            if len(segs) == 2 and method == "GET":
                if not self._can_read_project(actor, project):
                    return self._auth_error(403, "Forbidden")
                return 200, self._task_resource(task)
            if len(segs) == 2 and method == "PATCH":
                if not self._can_manage_project(actor, project):
                    return self._auth_error(403, "Forbidden")
                if project["state"] == "closed":
                    return self._auth_error(409, "ProjectClosed")
                payload = body or {}
                if "status" in payload:
                    if (
                        task["status"] == "completed"
                        and payload["status"] != "completed"
                    ):
                        return self._auth_error(409, "StateConflict")
                    task["status"] = payload["status"]
                if "title" in payload:
                    task["title"] = payload["title"]
                if "dueDate" in payload:
                    task["dueDate"] = payload["dueDate"]
                task["lastUpdated"] = _iso_now()
                return 200, self._task_resource(task)
            if len(segs) == 3 and method == "POST":
                action = segs[2]
                if action == "recall":
                    if not self._can_manage_project(actor, project):
                        return self._auth_error(403, "Forbidden")
                    if project["state"] == "closed":
                        return self._auth_error(409, "ProjectClosed")
                    if task["status"] not in ("open", "inProgress"):
                        return self._auth_error(409, "TaskFinalState")
                    previous_owner = task.get("owner")
                    task["owner"] = None
                    task["status"] = "open"
                    task["lastUpdated"] = _iso_now()
                    self._emit_task_assignment_event(
                        task,
                        project,
                        previous_owner=previous_owner,
                        owner=None,
                        status="open",
                        action="recalled",
                        actor_sub=actor["sub"],
                    )
                    if self.emit_recall_state_event:
                        self._emit_task_state_event(task, project, status="open")
                    return 200, self._task_resource(task)
                if action == "bypass":
                    reason = str((body or {}).get("reason") or "").strip()
                    if not reason:
                        return self._auth_error(400, "BypassReasonRequired")
                    if not self._can_manage_project(actor, project):
                        return self._auth_error(403, "Forbidden")
                    if project["state"] == "closed":
                        return self._auth_error(409, "ProjectClosed")
                    if task["status"] not in ("open", "inProgress"):
                        return self._auth_error(409, "TaskFinalState")
                    task["status"] = "bypassed"
                    task["lastUpdated"] = _iso_now()
                    self._emit_task_state_event(task, project, status="bypassed")
                    return 200, self._task_resource(task)
                if action == "transfer":
                    target = str((body or {}).get("targetOwner") or "")
                    if not target or target not in self.users:
                        return self._auth_error(400, "InvalidTarget")
                    if self.users[target]["status"] != "active":
                        return self._auth_error(400, "InvalidTarget")
                    if not self._can_manage_project(actor, project):
                        return self._auth_error(403, "Forbidden")
                    if project["state"] == "closed":
                        return self._auth_error(409, "ProjectClosed")
                    if task["status"] not in ("open", "inProgress"):
                        return self._auth_error(409, "TaskFinalState")
                    previous_owner = task.get("owner")
                    task["owner"] = target
                    task["lastUpdated"] = _iso_now()
                    self._emit_task_assignment_event(
                        task,
                        project,
                        previous_owner=previous_owner,
                        owner=target,
                        status=task["status"],
                        action="transferred",
                        actor_sub=actor["sub"],
                    )
                    return 200, self._task_resource(task)
                return self._auth_error(404, "NotFound")

        # ---- computed reads --------------------------------------------
        if segs == ["myFollowUps"] and method == "GET":
            owned_projects = [
                {
                    "id": project["id"],
                    "name": project["name"],
                    "customerExternalId": project["customerExternalId"],
                    "state": project["state"],
                    "executionReadiness": project.get("executionReadiness", "pending"),
                }
                for project in self.projects.values()
                if project.get("ownerUserId") == actor["sub"]
                and project["state"] == "active"
            ]
            now = datetime.now(UTC)
            follow_tasks = []
            for task in self.tasks.values():
                if task.get("owner") != actor["sub"] or task["status"] not in (
                    "open",
                    "inProgress",
                ):
                    continue
                due = task.get("dueDate")
                overdue = False
                if due:
                    try:
                        overdue = datetime.fromisoformat(due) < now
                    except ValueError:
                        overdue = False
                follow_tasks.append(
                    {
                        "id": task["id"],
                        "title": task["title"],
                        "customerProjectId": task["customerProjectId"],
                        "status": task["status"],
                        "dueDate": due,
                        "overdue": overdue,
                    }
                )
            return 200, {"projects": owned_projects, "tasks": follow_tasks}

        if segs == ["overdueTask"] and method == "GET":
            now = datetime.now(UTC)
            visible: set[str] | None = None
            if self._is_admin(actor) or self._is_readonly(actor):
                visible = None
            elif "programManager" in actor["roles"]:
                owners = {actor["sub"], *actor.get("supervised", set())}
                visible = {
                    project["id"]
                    for project in self.projects.values()
                    if project.get("ownerUserId") in owners
                }
            elif "customerProjectManager" in actor["roles"]:
                visible = {
                    project["id"]
                    for project in self.projects.values()
                    if project.get("ownerUserId") == actor["sub"]
                }
            else:
                visible = set()
            entries = []
            for task in self.tasks.values():
                if task["status"] in ("completed", "bypassed", "cancelled"):
                    continue
                project_id = task["customerProjectId"]
                if visible is not None and project_id not in visible:
                    continue
                due_raw = task.get("dueDate")
                if not due_raw:
                    continue
                try:
                    due = datetime.fromisoformat(due_raw)
                except ValueError:
                    continue
                if due >= now:
                    continue
                project = self.projects.get(project_id, {})
                days = max(0, (now - due).days)
                entries.append(
                    {
                        "id": task["id"],
                        "href": f"{PM_BASE_PATH}/projectTask/{task['id']}",
                        "@type": "OverdueTask",
                        "title": task["title"],
                        "status": task["status"],
                        "owner": task.get("owner"),
                        "customerProjectId": project_id,
                        "customerExternalId": project.get("customerExternalId"),
                        "dueDate": due_raw,
                        "daysPastDue": days,
                    }
                )
            return 200, entries

        # ---- rules (readonly refusal + admin/pgm reads) ----------------
        if segs == ["projectAssignmentRule"]:
            if method == "POST":
                if not (actor["roles"] & {"admin", "programManager"}):
                    return self._auth_error(403, "Forbidden")
                payload = body or {}
                rule = {
                    "id": str(uuid.uuid4()),
                    "priority": payload.get("priority"),
                    "customerExternalId": payload.get("customerExternalId"),
                    "targetUserId": payload.get("targetUserId"),
                    "active": payload.get("active", True),
                }
                self.rules.append(rule)
                return 201, rule
            if method == "GET":
                if not (actor["roles"] & {"admin", "programManager"}):
                    return self._auth_error(403, "Forbidden")
                return 200, list(self.rules)

        return self._auth_error(404, "NotFound")

    def _claim_project(
        self, actor: dict[str, Any], project: dict[str, Any]
    ) -> tuple[int, Any]:
        # Delivered guard order (DEPLOY-09; design › Claim rule on an owned
        # row): Cedar-equivalent role, closed, caller coverage, owned, claim.
        if not (actor["roles"] & {"customerProjectManager", "programManager", "admin"}):
            return self._auth_error(403, "Forbidden")
        if project["state"] == "closed":
            return self._auth_error(409, "ProjectClosed")
        if not self._is_pm(actor) or not self._covers(
            actor, str(project["customerExternalId"])
        ):
            return self._auth_error(
                400, "InvalidTarget", "caller does not cover the customer"
            )
        if project.get("ownerUserId") is not None:
            return self._auth_error(
                409, "AlreadyClaimed", "the project already has an owner"
            )
        project["ownerUserId"] = actor["sub"]
        project["lastUpdated"] = _iso_now()
        self._emit_assignment_event(
            project,
            previous_owner=None,
            owner=actor["sub"],
            actor_sub=actor["sub"],
            mode="claim",
        )
        return 200, self._project_resource(project)

    def _assign_project(
        self,
        actor: dict[str, Any],
        project: dict[str, Any],
        payload: dict[str, Any],
        *,
        transfer: bool,
    ) -> tuple[int, Any]:
        owner = project.get("ownerUserId")
        if owner is None:
            allowed = self._is_admin(actor) or "programManager" in actor["roles"]
        elif transfer:
            allowed = (
                self._is_admin(actor)
                or (owner == actor["sub"] and self._is_pm(actor))
                or (
                    "programManager" in actor["roles"]
                    and owner in actor.get("supervised", set())
                )
            )
        else:
            allowed = self._is_admin(actor) or (
                "programManager" in actor["roles"]
                and owner in actor.get("supervised", set())
            )
        if not allowed:
            return self._auth_error(403, "Forbidden")
        if project["state"] == "closed":
            return self._auth_error(409, "ProjectClosed")
        if not transfer and owner is not None:
            return self._auth_error(409, "StateConflict")
        if transfer and owner is None:
            return self._auth_error(409, "StateConflict")
        target = str(payload.get("targetOwner", ""))
        target_actor = next(
            (a for a in self.tokens.values() if a["sub"] == target), None
        )
        if (
            target_actor is None
            or not self._is_pm(target_actor)
            or not self._covers(target_actor, str(project["customerExternalId"]))
        ):
            return self._auth_error(
                400, "InvalidTarget", "target does not cover the project's customer"
            )
        project["ownerUserId"] = target
        project["lastUpdated"] = _iso_now()
        self._emit_assignment_event(
            project,
            previous_owner=owner,
            owner=target,
            actor_sub=actor["sub"],
            mode="transfer" if transfer else "assign",
        )
        return 200, self._project_resource(project)

    def _ready_for_execution(
        self, actor: dict[str, Any], project: dict[str, Any]
    ) -> tuple[int, Any]:
        if not self._can_manage_project(actor, project):
            return self._auth_error(403, "Forbidden")
        if project["state"] == "closed":
            return self._auth_error(409, "ProjectClosed")
        open_items = self._open_items(self._handoff_items(project["id"]))
        if open_items:
            labels = ", ".join(item["label"] for item in open_items)
            return 409, {
                "code": "409",
                "reason": "OpenMandatoryChecklistItems",
                "message": f"Open mandatory handoff items: {labels}",
                "openItems": open_items,
            }
        project["executionReadiness"] = "ready"
        project["lastUpdated"] = _iso_now()
        return 200, self._project_resource(project)

    def _patch_project(
        self, actor: dict[str, Any], project: dict[str, Any], payload: dict[str, Any]
    ) -> tuple[int, Any]:
        if not self._can_manage_project(actor, project):
            return self._auth_error(403, "Forbidden")
        allowed_keys = {"name", "description", "state"}
        unknown = set(payload) - allowed_keys
        if unknown:
            return self._auth_error(
                400, "InvalidInput", f"unknown fields: {sorted(unknown)}"
            )
        if project["state"] == "closed":
            return self._auth_error(409, "ProjectClosed", "the project is closed")
        new_state = payload.get("state")
        if new_state == "closed":
            checklist_id, items = self._closure_items(project["id"])
            if checklist_id is None:
                return self._auth_error(
                    409,
                    "NoClosureChecklist",
                    "The project has no closure checklist",
                )
            open_items = self._open_items(items)
            if open_items:
                labels = ", ".join(item["label"] for item in open_items)
                return 409, {
                    "code": "409",
                    "reason": "OpenMandatoryClosureItems",
                    "message": f"Open mandatory closure items: {labels}",
                    "openItems": open_items,
                }
            if self._acceptance_for_project(project["id"]) is None:
                return self._auth_error(
                    409,
                    "MissingCustomerAcceptance",
                    "The project has no captured customer acceptance",
                )
            project["state"] = "closed"
            project["lastUpdated"] = _iso_now()
            event = {
                "type": "galaxy.project-management.CustomerProjectStateChangeEvent",
                "source": "project-management",
                "subject": project["id"],
                "data": {"customerProjectId": project["id"], "state": "closed"},
            }
            self._emit(f"/projects/{project['id']}", event)
            return 200, self._project_resource(project)
        for key in ("name", "description", "state"):
            if key in payload and payload[key] is not None:
                project[key] = payload[key]
        project["lastUpdated"] = _iso_now()
        return 200, self._project_resource(project)

    def _complete_item(
        self, actor: dict[str, Any], item_id: str, payload: dict[str, Any]
    ) -> tuple[int, Any]:
        item = self.items.get(item_id)
        if item is None:
            return self._auth_error(404, "NotFound")
        checklist = self.checklists.get(item["projectChecklistId"])
        if checklist is None:
            return self._auth_error(404, "NotFound")
        project = self.projects.get(checklist["customerProjectId"])
        if project is None:
            return self._auth_error(404, "NotFound")
        if not self._can_manage_project(actor, project):
            return self._auth_error(403, "Forbidden")
        if project["state"] == "closed":
            return self._auth_error(409, "ProjectClosed")
        is_acceptance = item.get("itemKey") == CUSTOMER_ACCEPTANCE_KEY
        if is_acceptance and self._acceptance_for_project(project["id"]) is not None:
            return self._auth_error(
                409, "ImmutableRecord", "The customer-acceptance record is immutable"
            )
        if item["state"] == "complete":
            return 200, self._item_resource(item)
        item["state"] = "complete"
        item["completedByUserId"] = actor["sub"]
        item["completedAt"] = _iso_now()
        if is_acceptance:
            acceptance_id = str(uuid.uuid4())
            acceptance = {
                "id": acceptance_id,
                "customerProjectId": project["id"],
                "acceptedByUserId": actor["sub"],
                "acceptedAt": item["completedAt"],
                "evidenceReference": payload.get("evidenceReference"),
            }
            self.acceptances[acceptance_id] = acceptance
        event = {
            "type": EVENT_CHECKLIST_STATE,
            "source": "project-management",
            "subject": checklist["id"],
            "data": {
                "customerProjectId": project["id"],
                "kind": checklist["kind"],
                "itemId": item_id,
                "state": "complete",
                "completedByUserId": actor["sub"],
            },
        }
        self._emit(f"/projects/{project['id']}", event)
        return 200, self._item_resource(item)


# ---------------------------------------------------------------------------
# Live transport (HTTP + WebSocket + DSQL legacy fixture)
# ---------------------------------------------------------------------------


class _ConnectionClosed(Exception):
    pass


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _ws_send_text(sock: socket.socket, text: str) -> None:
    payload = text.encode()
    header = bytearray([0x81])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header += struct.pack("!H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack("!Q", length)
    mask = os.urandom(4)
    header += mask
    masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buffer = b""
    while len(buffer) < size:
        chunk = sock.recv(size - len(buffer))
        if not chunk:
            raise _ConnectionClosed("socket closed")
        buffer += chunk
    return buffer


def _ws_recv_text(sock: socket.socket) -> str:
    while True:
        head = _recv_exact(sock, 2)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask_key = _recv_exact(sock, 4) if masked else b""
        payload = _recv_exact(sock, length)
        if masked:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        if opcode == 0x9:  # ping -> pong
            mask = os.urandom(4)
            pong = bytearray([0x8A, 0x80 | len(payload)])
            pong += mask
            pong += bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            sock.sendall(bytes(pong))
            continue
        if opcode == 0x8:  # close
            raise _ConnectionClosed("close frame")
        if opcode in (0x1, 0x0):
            return payload.decode(errors="replace")


class LiveSubscription:
    """Minimal AppSync Events WebSocket client (stdlib only): handshake with
    the Cognito JWT in the ``header-<base64url>`` subprotocol, ``subscribe``
    with the channel, and event frames collected in ``events``."""

    def __init__(self, token: str, channel: str, events_url: str) -> None:
        self.token = token
        self.channel = channel
        self.events_url = events_url
        self.accepted = False
        self.refused_reason = ""
        self.events: list[dict[str, Any]] = []
        self.sock: socket.socket | None = None
        self.sub_id = str(uuid.uuid4())

    def open(self) -> None:
        parsed = urllib.parse.urlsplit(self.events_url)
        if parsed.scheme not in ("wss", "ws"):
            raise SmokeError(
                f"events URL must be wss:// or ws:// (got {self.events_url})"
            )
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/event/realtime"
        http_host = host.replace(".appsync-realtime-api.", ".appsync-api.")
        auth_header = {
            "host": http_host,
            "Authorization": f"Bearer {self.token}",
        }
        protocol = "header-" + _b64url(json.dumps(auth_header).encode())
        key = _b64url(os.urandom(16))
        raw_sock = socket.create_connection((host, port), timeout=20)
        sock = (
            ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
            if parsed.scheme == "wss"
            else raw_sock
        )
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Protocol: {protocol}, aws-appsync-event-ws\r\n\r\n"
        )
        sock.sendall(request.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
        status_line = response.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in status_line:
            sock.close()
            self.accepted = False
            self.refused_reason = f"handshake refused ({status_line})"
            return
        self.sock = sock
        sock.settimeout(5)
        _ws_send_text(sock, json.dumps({"type": "connection_init"}))
        # Wait for connection_ack (optional per protocol, but harmless).
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                frame = json.loads(_ws_recv_text(sock))
            except (OSError, _ConnectionClosed, json.JSONDecodeError):
                break
            if frame.get("type") == "connection_ack":
                break
        protocol_header = f"Bearer {self.token}"
        subscribe = {
            "type": "subscribe",
            "id": self.sub_id,
            "channel": self.channel,
            "authorization": {"Authorization": protocol_header},
        }
        _ws_send_text(sock, json.dumps(subscribe))
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                frame = json.loads(_ws_recv_text(sock))
            except (OSError, _ConnectionClosed, json.JSONDecodeError) as exc:
                self.accepted = False
                self.refused_reason = f"subscription refused ({exc})"
                return
            if frame.get("type") == "subscribe_success":
                self.accepted = True
                return
            if frame.get("type") == "subscribe_error":
                self.accepted = False
                errors = frame.get("errors") or []
                self.refused_reason = (
                    "; ".join(
                        str(err.get("errorType") or err.get("message") or err)
                        if isinstance(err, dict)
                        else str(err)
                        for err in errors
                    )
                    or "subscribe_error"
                )
                return
        self.accepted = False
        self.refused_reason = "no subscription acknowledgement"

    def wait_until(
        self, predicate: Callable[[list[dict[str, Any]]], bool], timeout_s: float
    ) -> bool:
        if not self.accepted or self.sock is None:
            return False
        deadline = time.time() + timeout_s
        sock = self.sock
        while time.time() < deadline:
            if predicate(self.events):
                return True
            sock.settimeout(min(1.0, max(0.1, deadline - time.time())))
            try:
                text = _ws_recv_text(sock)
            except TimeoutError:
                continue
            except (OSError, _ConnectionClosed):
                break
            try:
                frame = json.loads(text)
            except json.JSONDecodeError:
                continue
            if frame.get("type") == "data":
                self.events.extend(_events_from_data_frame(frame))
        return predicate(self.events)

    def close(self) -> None:
        if self.sock is not None:
            try:
                _ws_send_text(
                    self.sock,
                    json.dumps({"type": "unsubscribe", "id": self.sub_id}),
                )
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


class LiveSmokeApi:
    """Live dev API client (HTTP + AppSync Events WebSocket + DSQL fixture)."""

    is_live = True
    order_wait_seconds = 240.0
    order_poll_seconds = 5.0

    def __init__(
        self,
        *,
        api_url: str,
        output_values: dict[str, Any],
        region: str,
        events_url: str | None = None,
    ) -> None:
        self.pm_base = api_url.rstrip("/")
        self.outputs = output_values
        self.region = region
        parsed = urllib.parse.urlsplit(api_url)
        self._host_guard = parsed.hostname or ""
        self.cpq_base = self._resolve_cpq_base()
        self.product_ordering_url = self._resolve_product_ordering_url()
        self.events_url = events_url or self._resolve_events_url()
        self.timeout_s = 30
        self.dsql_endpoint = str(
            (output_values.get(FOUNDATION_STACK) or {}).get("DsqlClusterEndpoint", "")
        )

    def _resolve_cpq_base(self) -> str:
        cpq = self.outputs.get(CPQ_SIMULATOR_STACK) or {}
        endpoint = cpq.get("ApiEndpoint")
        if not endpoint:
            raise ConfigError(
                f"{CPQ_SIMULATOR_STACK}.ApiEndpoint not found — pass --api-url only "
                "after the CPQ simulator stack is deployed"
            )
        return str(endpoint).rstrip("/") + CPQ_SIM_PATH

    def _resolve_product_ordering_url(self) -> str:
        """The ProductOrdering ApiEndpoint the CPQ simulator is pointed at for
        the order leg (from the stack outputs; config-only, no deploy)."""
        po = self.outputs.get(PRODUCT_ORDERING_STACK) or {}
        endpoint = po.get("ApiEndpoint")
        if not endpoint:
            raise ConfigError(
                f"{PRODUCT_ORDERING_STACK}.ApiEndpoint not found — cannot point the "
                "CPQ simulator at ProductOrdering for the order leg"
            )
        url = str(endpoint).rstrip("/")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ConfigError(
                f"{PRODUCT_ORDERING_STACK}.ApiEndpoint is not an https URL: {url}"
            )
        return url

    def _resolve_events_url(self) -> str:
        env_url = os.environ.get("GALAXY_APPSYNC_EVENTS_URL")
        if env_url:
            return self._normalize_events_url(env_url)
        for stack_outputs in self.outputs.values():
            if not isinstance(stack_outputs, dict):
                continue
            for key, value in stack_outputs.items():
                if not isinstance(value, str):
                    continue
                lowered = key.lower()
                if (
                    ("events" in lowered or "realtime" in lowered)
                    and ("url" in lowered or "endpoint" in lowered)
                    and value.startswith(("wss://", "https://"))
                ):
                    return self._normalize_events_url(value)
        raise ConfigError(
            "AppSync Events URL not found in outputs — pass --events-url (or set "
            "GALAXY_APPSYNC_EVENTS_URL)"
        )

    @staticmethod
    def _normalize_events_url(url: str) -> str:
        url = url.rstrip("/")
        if url.startswith(("wss://", "ws://")):
            if url.endswith("/event/realtime"):
                return url
            return url + "/event/realtime"
        parsed = urllib.parse.urlsplit(url)
        realtime_host = (parsed.hostname or "").replace(
            ".appsync-api.", ".appsync-realtime-api."
        )
        return f"wss://{realtime_host}/event/realtime"

    def _cpq_request(
        self,
        method: str,
        path: str,
        *,
        token: str,
        body: Any = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]:
        url = self.cpq_base + path
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, raw.decode(errors="replace")[:200]
        except urllib.error.URLError as exc:
            raise SmokeError(f"could not reach {url}: {exc.reason}") from exc

    def request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]:
        url = self.pm_base + path
        headers: dict[str, str] = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                parsed = raw.decode(errors="replace")[:200]
            return exc.code, parsed
        except urllib.error.URLError as exc:
            raise SmokeError(f"could not reach {url}: {exc.reason}") from exc

    @staticmethod
    def _jwt_sub(token: str) -> str:
        try:
            payload = token.split(".")[1]
            padded = payload + "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded))
            return str(claims.get("sub", ""))
        except Exception as exc:
            raise SmokeError(f"could not read sub from token: {exc}") from exc

    def actor_sub(self, token: str) -> str:
        return self._jwt_sub(token)

    def begin_order_intake(self, token: str) -> str | None:
        """Point the CPQ simulator's ``targetUrl`` at ProductOrdering for the
        run and return the prior value so it can be restored afterwards.

        The release smoke restores the simulator to the OrderIntakeStub, so
        without this repoint the accepted order never reaches ProductOrdering
        and the order leg's queue entry never appears (DEPLOY-02)."""
        status, body = self._cpq_request("GET", "/config", token=token)
        if status != 200 or not isinstance(body, dict):
            raise SmokeError(f"CPQ simulator config GET returned HTTP {status}: {body}")
        prior = body.get("targetUrl")
        prior_target = str(prior) if isinstance(prior, str) and prior else None
        status, body = self._cpq_request(
            "PUT",
            "/config",
            token=token,
            body={"targetUrl": self.product_ordering_url},
        )
        if status != 200:
            raise SmokeError(
                f"CPQ simulator config PUT targetUrl=ProductOrdering returned "
                f"HTTP {status}: {body}"
            )
        return prior_target

    def restore_order_intake(self, token: str, prior_target_url: str | None) -> None:
        status, body = self._cpq_request(
            "PUT",
            "/config",
            token=token,
            body={"targetUrl": prior_target_url},
        )
        if status != 200:
            raise SmokeError(
                f"CPQ simulator config PUT restore targetUrl returned HTTP {status}: "
                f"{body}"
            )

    def submit_cpq_order(self, token: str) -> tuple[int, Any]:
        status, body = self._cpq_request(
            "PUT", "/scenario", token=token, body={"scenario": "happy"}
        )
        if status != 200:
            raise SmokeError(f"CPQ scenario happy returned HTTP {status}: {body}")
        return self._cpq_request(
            "POST",
            "/submissions",
            token=token,
            body={"channel": "sync"},
            idempotency_key=_new_idem("cpq"),
        )

    def read_product_order(self, token: str, order_id: str) -> tuple[int, Any]:
        """Read the order back from ProductOrdering: the acceptance proof that
        the submitted CPQ order reached the real target (not a stub)."""
        url = (
            f"{self.product_ordering_url}{PRODUCT_ORDERING_BASE_PATH}/productOrder/"
            f"{urllib.parse.quote(order_id, safe='')}"
        )
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
        request = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, raw.decode(errors="replace")[:200]
        except urllib.error.URLError as exc:
            raise SmokeError(f"could not reach {url}: {exc.reason}") from exc

    def accept_order(self, token: str) -> str:
        return _accept_order(self, token)

    def subscribe(self, token: str, channel: str) -> LiveSubscription:
        subscription = LiveSubscription(token, channel, self.events_url)
        try:
            subscription.open()
        except (OSError, SmokeError) as exc:
            subscription.accepted = False
            subscription.refused_reason = str(exc)
        return subscription

    def prepare_missing_acceptance_project(self, token: str, name: str) -> str:
        """Create a project while the closure template is inactive (so it has no
        closure checklist), then insert a legacy closure checklist with a
        completed mandatory non-acceptance item (no customer-acceptance record)
        via DSQL — the state the closure gate's third check (MissingCustomerAcceptance)
        guards. The closure template invariant prevents reaching this precondition
        through the creation APIs alone."""
        if not self.dsql_endpoint:
            raise ConfigError(
                f"{FOUNDATION_STACK}.DsqlClusterEndpoint missing — needed for the "
                "MissingCustomerAcceptance precondition"
            )
        status, body = self.request(
            "POST",
            "/customerProject",
            token=token,
            body={"customerExternalId": "customer-a", "name": name},
            idempotency_key=_new_idem("missing-acc-project"),
        )
        if status != 201 or not isinstance(body, dict) or not body.get("id"):
            raise SmokeError(f"manual project create returned HTTP {status}: {body}")
        project_id = str(body["id"])
        from aurora_dsql_psycopg import connect  # type: ignore[import-untyped]

        conn = connect(host=self.dsql_endpoint, region=self.region, user="admin")
        conn.autocommit = True
        checklist_id = str(uuid.uuid4())
        item_id = str(uuid.uuid4())
        try:
            with conn.transaction(), conn.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO project_checklist "
                    "(id, customer_project_id, kind, template_id) "
                    "VALUES (%s, %s, 'closure', NULL)",
                    (checklist_id, project_id),
                )
            with conn.transaction(), conn.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO project_checklist_item "
                    "(id, project_checklist_id, template_item_id, item_key, label, "
                    "mandatory, state, completed_by_user_id, completed_at) "
                    "VALUES (%s, %s, NULL, NULL, %s, true, 'complete', %s, now())",
                    (
                        item_id,
                        checklist_id,
                        "Supplier invoice clearance",
                        "smoke-fixture",
                    ),
                )
        finally:
            conn.close()
        return project_id


# ---------------------------------------------------------------------------
# Smoke legs
# ---------------------------------------------------------------------------


def _reason(body: Any) -> str:
    return str(body.get("reason", "")) if isinstance(body, dict) else ""


def _message(body: Any) -> str:
    return str(body.get("message", "")) if isinstance(body, dict) else ""


def _open_items(body: Any) -> list[dict[str, Any]]:
    items = body.get("openItems") if isinstance(body, dict) else None
    return (
        [item for item in items if isinstance(item, dict)]
        if isinstance(items, list)
        else []
    )


def _find_acceptance_item(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in items:
        if item.get("itemKey") == CUSTOMER_ACCEPTANCE_KEY:
            return item
        if "acceptance" in str(item.get("label", "")).lower():
            return item
    return None


def _race_claims(
    api: SmokeApi,
    project_id: str,
    tokens: list[str],
    prefix: str,
) -> list[tuple[int, Any]]:
    def call(token: str) -> tuple[int, Any]:
        return api.request(
            "POST",
            f"/customerProject/{project_id}/claim",
            token=token,
            idempotency_key=_new_idem(f"{prefix}-{uuid.uuid4().hex[:6]}"),
        )

    if getattr(api, "is_live", False):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(call, token) for token in tokens]
            return [future.result() for future in futures]
    return [call(token) for token in tokens]


def _is_orderfeed_queue_project(api: SmokeApi, token: str, entry_id: str) -> bool:
    """True when the queue entry's project is the customer-a active unassigned
    ``orderFeed`` project (the projection's find-or-create target)."""
    detail_status, detail = api.request(
        "GET", f"/customerProject/{entry_id}", token=token
    )
    return (
        detail_status == 200
        and isinstance(detail, dict)
        and detail.get("customerExternalId") == "customer-a"
        and detail.get("source") == "orderFeed"
        and detail.get("state") == "active"
        and detail.get("ownerUserId") is None
    )


def _existing_orderfeed_project_in_queue(
    api: SmokeApi, token: str, queue: list[Any]
) -> str | None:
    """The id of a customer-a active unassigned ``orderFeed`` project already
    in the queue (the projection's find-or-create target), or None."""
    for entry in queue:
        if not isinstance(entry, dict):
            continue
        entry_id = entry.get("id")
        if (
            not entry_id
            or entry.get("customerExternalId") != "customer-a"
            or entry.get("state") != "active"
        ):
            continue
        if _is_orderfeed_queue_project(api, token, str(entry_id)):
            return str(entry_id)
    return None


def _accept_order(api: SmokeApi, token: str) -> str:
    """Submit one CPQ happy order and return the project it lands on.

    The order-feed projection find-or-create (repository.py
    ``find_or_create_orderfeed_project``) reuses the customer's existing active
    ``orderFeed`` project, so the accepted order either creates a new
    unassigned queue entry (fresh environment) or joins the existing active
    unassigned customer-a orderFeed project in the queue. Both cases must also
    prove ProductOrdering accepted the order: the CPQ sync submission reports
    ``status == completed`` with a 2xx ``responseStatus`` and an ``orderId``,
    and ``GET /productOrder/{orderId}`` on ProductOrdering returns 200."""
    before_status, before = api.request(
        "GET", "/unassignedQueue?limit=100", token=token
    )
    if before_status != 200 or not isinstance(before, list):
        raise SmokeError(
            f"could not read the unassigned queue: {before_status} {before}"
        )
    before_ids = {str(entry.get("id")) for entry in before if isinstance(entry, dict)}
    existing_orderfeed = _existing_orderfeed_project_in_queue(api, token, before)
    status, body = api.submit_cpq_order(token)
    if status not in (200, 201, 202) or not isinstance(body, dict):
        raise SmokeError(f"CPQ submission returned HTTP {status}: {body}")
    submission_status = body.get("status")
    if submission_status != "completed":
        raise SmokeError(
            f"CPQ submission did not complete: status={submission_status!r} "
            f"responseStatus={body.get('responseStatus')!r}"
        )
    response_status = body.get("responseStatus")
    if not isinstance(response_status, int) or not (200 <= response_status < 300):
        raise SmokeError(
            f"CPQ submission target returned HTTP {response_status!r}; the order "
            "was not accepted by ProductOrdering"
        )
    order_id = body.get("orderId")
    if not isinstance(order_id, str) or not order_id:
        raise SmokeError("CPQ submission completed without an orderId")
    deadline = time.time() + float(getattr(api, "order_wait_seconds", 240.0))
    poll = float(getattr(api, "order_poll_seconds", 5.0))
    accepted = False
    queue_entry_found = False
    while time.time() < deadline:
        order_status, order_body = api.read_product_order(token, order_id)
        if order_status == 200 and isinstance(order_body, dict):
            accepted = True
        queue_status, queue = api.request(
            "GET", "/unassignedQueue?limit=100", token=token
        )
        if queue_status == 200 and isinstance(queue, list):
            entries = {
                str(entry["id"]): entry
                for entry in queue
                if isinstance(entry, dict) and entry.get("id")
            }
            for entry_id, entry in entries.items():
                if (
                    entry.get("customerExternalId") == "customer-a"
                    and entry.get("state") == "active"
                    and entry_id not in before_ids
                    and _is_orderfeed_queue_project(api, token, entry_id)
                ):
                    queue_entry_found = True
                    if accepted:
                        return entry_id
            if existing_orderfeed is not None and existing_orderfeed in entries:
                entry = entries[existing_orderfeed]
                if (
                    entry.get("customerExternalId") == "customer-a"
                    and entry.get("state") == "active"
                ):
                    queue_entry_found = True
                    if accepted:
                        return existing_orderfeed
        time.sleep(poll)
    if accepted and not queue_entry_found:
        raise SmokeError(
            f"product order {order_id} was accepted by ProductOrdering but no "
            "unassigned customer-a queue entry (new or existing active orderFeed "
            "project) appeared within the wait"
        )
    if queue_entry_found and not accepted:
        raise SmokeError(
            f"product order {order_id} was not confirmed readable from "
            f"ProductOrdering (CPQ submission status {submission_status!r}) "
            "within the wait"
        )
    raise SmokeError(
        "accepted CPQ order did not appear in the unassigned queue within 240 s"
    )


def _recall_assignment_received(events: list[dict[str, Any]], task_id: str) -> bool:
    """True when the project channel carries the recall's guaranteed
    ``ProjectTaskAssignmentChangeEvent`` (subject task id, owner null, status
    open)."""
    for event in events:
        if event.get("type") != EVENT_TASK_ASSIGNMENT:
            continue
        if event.get("subject") != task_id:
            continue
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if data.get("ownerUserId") is None and data.get("status") == "open":
            return True
    return False


def _recall_state_received(events: list[dict[str, Any]], task_id: str) -> bool:
    """True when the project channel also carries the paired
    ``ProjectTaskStateChangeEvent`` (best-effort per m-3409)."""
    return any(
        event.get("type") == EVENT_TASK_STATE and event.get("subject") == task_id
        for event in events
    )


def run_smoke(api: SmokeApi, env: dict[str, str]) -> int:
    """Run every revised-spec smoke leg; return 0 on all-green, 1 otherwise."""
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(
            f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")
        )
        if not ok:
            failures.append(name)

    admin = env["admin"]
    pm1 = env["pm1"]
    pm2 = env["pm2"]
    pgm = env["pgm"]
    readonly = env["readonly"]
    prior_target_url: str | None = None
    intake_open = False

    try:
        api.actor_sub(admin)
        pm1_sub = api.actor_sub(pm1)
        pm2_sub = api.actor_sub(pm2)
        prior_target_url = api.begin_order_intake(admin)
        intake_open = True

        # ---- 1. order -> queue ------------------------------------------
        order_project_id = api.accept_order(admin)
        status, queue = api.request("GET", "/unassignedQueue?limit=100", token=admin)
        queue_ok = status == 200 and isinstance(queue, list)
        entry = (
            next(
                (
                    item
                    for item in queue
                    if isinstance(item, dict) and item.get("id") == order_project_id
                ),
                None,
            )
            if queue_ok
            else None
        )
        entry_dict = entry or {}
        summary_only = (
            entry is not None
            and "sites" not in entry_dict
            and "tasks" not in entry_dict
        )
        check(
            "order → queue: accepted order appears in the summary-only unassigned queue",
            summary_only
            and entry_dict.get("customerExternalId") == "customer-a"
            and entry_dict.get("state") == "active",
            f"project={order_project_id}",
        )

        # ---- 2. two-claim race ------------------------------------------
        # Legs 2-7 run on a fresh customer-a project created through the manual
        # API so its handoff and closure checklists are instantiated from the
        # active seeded templates, while the reusable orderFeed order-leg
        # project (order_project_id) is never claimed and stays unassigned for
        # repeat runs (CR-14). Created before leg 6 deactivates the closure
        # template so the closure checklist exists.
        status, fresh_project = api.request(
            "POST",
            "/customerProject",
            token=admin,
            body={
                "customerExternalId": "customer-a",
                "name": FRESH_PROJECT_NAME,
            },
            idempotency_key=_new_idem("fresh-project"),
        )
        checklist_project_id = (
            str(fresh_project["id"])
            if status == 201 and isinstance(fresh_project, dict)
            else ""
        )
        check(
            "legs 2-7 setup: fresh customer-a project created (handoff and closure checklists)",
            status == 201 and bool(checklist_project_id),
            f"status={status} project={checklist_project_id}",
        )
        results = _race_claims(api, checklist_project_id, [pm1, pm2], "race")
        statuses = sorted(result[0] for result in results)
        winner_index = next(
            (i for i, result in enumerate(results) if result[0] == 200), None
        )
        loser_results = [result for result in results if result[0] == 409]
        loser_reason = _reason(loser_results[0][1]) if loser_results else ""
        owner_token = [pm1, pm2][winner_index] if winner_index is not None else pm1
        check(
            "two-claim race: exactly one 200 and one 409 AlreadyClaimed",
            statuses == [200, 409] and loser_reason == "AlreadyClaimed",
            f"statuses={statuses} loserReason={loser_reason}",
        )
        owner_sub = api.actor_sub(owner_token)
        owner = pm1 if owner_token == pm1 else pm2
        loser_token = pm2 if owner_token == pm1 else pm1
        status, project = api.request(
            "GET", f"/customerProject/{checklist_project_id}", token=owner
        )
        check(
            "claim winner owns the project and it left the queue",
            status == 200
            and isinstance(project, dict)
            and project.get("ownerUserId") == owner_sub,
            f"owner={project.get('ownerUserId') if isinstance(project, dict) else ''}",
        )
        status, queue_after = api.request(
            "GET", "/unassignedQueue?limit=100", token=admin
        )
        still_queued = bool(
            isinstance(queue_after, list)
            and any(
                isinstance(item, dict) and item.get("id") == checklist_project_id
                for item in queue_after
            )
        )
        check(
            "claimed project removed from the unassigned queue",
            status == 200 and not still_queued,
        )
        order_still_queued = bool(
            isinstance(queue_after, list)
            and any(
                isinstance(item, dict) and item.get("id") == order_project_id
                for item in queue_after
            )
        )
        check(
            "order → queue: reusable orderFeed project stays unassigned after the race",
            status == 200 and order_still_queued,
            f"project={order_project_id}",
        )

        # ---- 3. recall delivers the assignment event (state best-effort) --
        status, task = api.request(
            "POST",
            "/projectTask",
            token=owner,
            body={
                "customerProjectId": checklist_project_id,
                "title": "Smoke recall task",
            },
            idempotency_key=_new_idem("recall-task"),
        )
        task_created = status == 201 and isinstance(task, dict)
        task_id = str(task["id"]) if task_created else ""
        check(
            "task defaults to the project owner",
            task_created and task.get("owner") == owner_sub,
        )
        if task_created:
            status, patched = api.request(
                "PATCH",
                f"/projectTask/{task_id}",
                token=owner,
                body={"status": "inProgress"},
                idempotency_key=_new_idem("task-progress"),
            )
            check(
                "task moved to inProgress before recall",
                status == 200
                and isinstance(patched, dict)
                and patched.get("status") == "inProgress",
            )
        project_sub = api.subscribe(owner, f"/projects/{checklist_project_id}")
        if task_created:
            status, recalled = api.request(
                "POST",
                f"/projectTask/{task_id}/recall",
                token=owner,
                idempotency_key=_new_idem("task-recall"),
            )
            check(
                "recall returns the task open and unassigned",
                status == 200
                and isinstance(recalled, dict)
                and recalled.get("status") == "open"
                and recalled.get("owner") is None,
            )

            def _assignment_event(events: list[dict[str, Any]]) -> bool:
                return _recall_assignment_received(events, task_id)

            received = project_sub.wait_until(_assignment_event, 60.0)
            state_received = False
            if received:
                state_received = project_sub.wait_until(
                    lambda events: _recall_state_received(events, task_id), 2.0
                )
            types = sorted({str(event.get("type")) for event in project_sub.events})
            check(
                "recall delivers ProjectTaskAssignmentChangeEvent (state event best-effort per m-3409)",
                project_sub.accepted and received,
                f"accepted={project_sub.accepted} events={types} "
                f"stateEvent={'present' if state_received else 'absent'}",
            )
        project_sub.close()

        # ---- 4. follow-ups show projects + tasks only --------------------
        status, follow_task = api.request(
            "POST",
            "/projectTask",
            token=owner,
            body={
                "customerProjectId": checklist_project_id,
                "title": "Smoke follow-up task",
            },
            idempotency_key=_new_idem("followup-task"),
        )
        follow_task_id = (
            str(follow_task["id"])
            if status == 201 and isinstance(follow_task, dict)
            else ""
        )
        status, followups = api.request("GET", "/myFollowUps", token=owner)
        keys = set(followups.keys()) if isinstance(followups, dict) else set()
        raw = json.dumps(followups)
        project_ids = (
            [
                str(p.get("id"))
                for p in (followups.get("projects") or [])
                if isinstance(p, dict)
            ]
            if isinstance(followups, dict)
            else []
        )
        task_ids = (
            [
                str(t.get("id"))
                for t in (followups.get("tasks") or [])
                if isinstance(t, dict)
            ]
            if isinstance(followups, dict)
            else []
        )
        check(
            "follow-ups show projects + tasks only (no checklistItems)",
            status == 200
            and keys == {"projects", "tasks"}
            and "checklistItems" not in raw
            and checklist_project_id in project_ids
            and follow_task_id in task_ids,
            f"keys={sorted(keys)}",
        )
        status, other_followups = api.request("GET", "/myFollowUps", token=loser_token)
        other_task_ids = (
            [
                str(t.get("id"))
                for t in (other_followups.get("tasks") or [])
                if isinstance(t, dict)
            ]
            if isinstance(other_followups, dict)
            else []
        )
        check(
            "follow-ups are scoped to the caller (other PM sees no entry)",
            status == 200 and follow_task_id not in other_task_ids,
        )

        # ---- 5. readiness gate ------------------------------------------
        # Runs on checklist_project_id (the fresh claimed project from leg 2,
        # whose handoff and closure checklists were instantiated at creation);
        # the reusable orderFeed order-leg project is never claimed (CR-14).
        status, handoff_checklists = api.request(
            "GET",
            f"/projectChecklist?customerProjectId={checklist_project_id}&kind=handoff",
            token=owner,
        )
        handoff_checklist_id = ""
        if (
            status == 200
            and isinstance(handoff_checklists, list)
            and handoff_checklists
        ):
            handoff_checklist_id = str(handoff_checklists[0]["id"])
        status, handoff_items = api.request(
            "GET",
            f"/projectChecklistItem?projectChecklistId={handoff_checklist_id}",
            token=owner,
        )
        items = handoff_items if isinstance(handoff_items, list) else []
        open_mandatory = [
            item
            for item in items
            if isinstance(item, dict)
            and item.get("mandatory")
            and item.get("state") == "open"
        ]
        open_optional = [
            item
            for item in items
            if isinstance(item, dict)
            and not item.get("mandatory")
            and item.get("state") == "open"
        ]
        status, refused = api.request(
            "POST",
            f"/customerProject/{checklist_project_id}/readyForExecution",
            token=owner,
            idempotency_key=_new_idem("ready-refused"),
        )
        named_ids = {str(item.get("id")) for item in _open_items(refused)}
        refused_ok = (
            status == 409
            and _reason(refused) == "OpenMandatoryChecklistItems"
            and bool(_open_items(refused))
            and all(str(item["id"]) in named_ids for item in open_mandatory)
        )
        check(
            "readiness gate 409 OpenMandatoryChecklistItems names the open mandatory items",
            refused_ok,
            f"openItems={len(_open_items(refused))}",
        )
        status, project_after_refusal = api.request(
            "GET", f"/customerProject/{checklist_project_id}", token=owner
        )
        check(
            "readiness stays pending after refusal",
            status == 200
            and isinstance(project_after_refusal, dict)
            and project_after_refusal.get("executionReadiness") == "pending",
        )
        completed_ok = True
        for item in open_mandatory:
            c_status, completed = api.request(
                "POST",
                f"/projectChecklistItem/{item['id']}/complete",
                token=owner,
                idempotency_key=_new_idem("handoff-complete"),
            )
            if not (
                c_status == 200
                and isinstance(completed, dict)
                and completed.get("state") == "complete"
            ):
                completed_ok = False
                break
        status, ready = api.request(
            "POST",
            f"/customerProject/{checklist_project_id}/readyForExecution",
            token=owner,
            idempotency_key=_new_idem("ready-ok"),
        )
        check(
            "readiness succeeds (ready) once mandatory handoff items are complete (optional item open does not block)",
            completed_ok
            and status == 200
            and isinstance(ready, dict)
            and ready.get("executionReadiness") == "ready"
            and bool(open_optional),
            f"optionalOpen={len(open_optional)}",
        )

        # ---- 6. closure refusal order ------------------------------------
        status, templates = api.request(
            "GET", "/projectChecklistTemplate?kind=closure", token=admin
        )
        closure_template_id = ""
        if status == 200 and isinstance(templates, list) and templates:
            closure_template_id = str(templates[0]["id"])
        status, toggled = api.request(
            "PATCH",
            f"/projectChecklistTemplate/{closure_template_id}",
            token=admin,
            body={"active": False},
            idempotency_key=_new_idem("closure-off"),
        )
        check(
            "closure template deactivated for the no-closure-checklist scenario",
            status == 200
            and isinstance(toggled, dict)
            and toggled.get("active") is False,
        )
        status, no_closure_project = api.request(
            "POST",
            "/customerProject",
            token=admin,
            body={
                "customerExternalId": "customer-a",
                "name": "Smoke no closure checklist",
            },
            idempotency_key=_new_idem("no-closure-project"),
        )
        no_closure_id = (
            str(no_closure_project["id"])
            if status == 201 and isinstance(no_closure_project, dict)
            else ""
        )
        status, close_refusal = api.request(
            "PATCH",
            f"/customerProject/{no_closure_id}",
            token=admin,
            body={"state": "closed"},
            idempotency_key=_new_idem("close-no-closure"),
        )
        check(
            "closure refusal order: NoClosureChecklist for a project without a closure checklist",
            status == 409 and _reason(close_refusal) == "NoClosureChecklist",
            f"reason={_reason(close_refusal)}",
        )
        missing_acceptance_id = api.prepare_missing_acceptance_project(
            admin, "Smoke missing customer acceptance"
        )
        status, missing_refusal = api.request(
            "PATCH",
            f"/customerProject/{missing_acceptance_id}",
            token=admin,
            body={"state": "closed"},
            idempotency_key=_new_idem("close-missing-acceptance"),
        )
        missing_reason = _reason(missing_refusal)
        missing_message = _message(missing_refusal).lower()
        check(
            "closure refusal order: MissingCustomerAcceptance with closure items complete",
            status == 409
            and missing_reason == "MissingCustomerAcceptance"
            and "acceptance" in missing_message,
            f"reason={missing_reason}",
        )
        status, restored = api.request(
            "PATCH",
            f"/projectChecklistTemplate/{closure_template_id}",
            token=admin,
            body={"active": True},
            idempotency_key=_new_idem("closure-on"),
        )
        check(
            "closure template reactivated after the no-closure scenario",
            status == 200
            and isinstance(restored, dict)
            and restored.get("active") is True,
        )
        status, open_project = api.request(
            "POST",
            "/customerProject",
            token=admin,
            body={
                "customerExternalId": "customer-a",
                "name": "Smoke open closure items",
            },
            idempotency_key=_new_idem("open-closure-project"),
        )
        open_project_id = (
            str(open_project["id"])
            if status == 201 and isinstance(open_project, dict)
            else ""
        )
        status, closure_checklists = api.request(
            "GET",
            f"/projectChecklist?customerProjectId={open_project_id}&kind=closure",
            token=admin,
        )
        closure_checklist_id = (
            str(closure_checklists[0]["id"])
            if status == 200
            and isinstance(closure_checklists, list)
            and closure_checklists
            else ""
        )
        status, closure_items_resp = api.request(
            "GET",
            f"/projectChecklistItem?projectChecklistId={closure_checklist_id}",
            token=admin,
        )
        closure_items = (
            closure_items_resp if isinstance(closure_items_resp, list) else []
        )
        open_mandatory_closure = [
            item
            for item in closure_items
            if isinstance(item, dict)
            and item.get("mandatory")
            and item.get("state") == "open"
        ]
        status, closure_open_refusal = api.request(
            "PATCH",
            f"/customerProject/{open_project_id}",
            token=admin,
            body={"state": "closed"},
            idempotency_key=_new_idem("close-open-items"),
        )
        closure_open_ids = {
            str(item.get("id")) for item in _open_items(closure_open_refusal)
        }
        check(
            "closure refusal order: OpenMandatoryClosureItems names the open mandatory closure items",
            status == 409
            and _reason(closure_open_refusal) == "OpenMandatoryClosureItems"
            and bool(_open_items(closure_open_refusal))
            and all(
                str(item["id"]) in closure_open_ids for item in open_mandatory_closure
            ),
            f"openItems={len(_open_items(closure_open_refusal))}",
        )

        # ---- 7. acceptance capture immutable -----------------------------
        status, main_closure_checklists = api.request(
            "GET",
            f"/projectChecklist?customerProjectId={checklist_project_id}&kind=closure",
            token=owner,
        )
        main_closure_id = (
            str(main_closure_checklists[0]["id"])
            if status == 200
            and isinstance(main_closure_checklists, list)
            and main_closure_checklists
            else ""
        )
        status, main_closure_items = api.request(
            "GET",
            f"/projectChecklistItem?projectChecklistId={main_closure_id}",
            token=owner,
        )
        items = main_closure_items if isinstance(main_closure_items, list) else []
        acceptance_item = _find_acceptance_item(items)
        for item in items:
            if (
                isinstance(item, dict)
                and item.get("mandatory")
                and item.get("state") == "open"
                and item is not acceptance_item
            ):
                api.request(
                    "POST",
                    f"/projectChecklistItem/{item['id']}/complete",
                    token=owner,
                    idempotency_key=_new_idem("closure-other-complete"),
                )
        acceptance_complete_ok = False
        if acceptance_item is not None:
            status, completed = api.request(
                "POST",
                f"/projectChecklistItem/{acceptance_item['id']}/complete",
                token=owner,
                body={"evidenceReference": "ev-smoke-1"},
                idempotency_key=_new_idem("acceptance-complete"),
            )
            acceptance_complete_ok = (
                status == 200
                and isinstance(completed, dict)
                and completed.get("state") == "complete"
                and completed.get("completedByUserId") == owner_sub
            )
        status, acceptances = api.request(
            "GET",
            f"/projectAcceptance?customerProjectId={checklist_project_id}",
            token=owner,
        )
        acceptance_list = acceptances if isinstance(acceptances, list) else []
        acceptance_record = acceptance_list[0] if acceptance_list else None
        acceptance_id = (
            str(acceptance_record["id"]) if isinstance(acceptance_record, dict) else ""
        )
        record_ok = (
            isinstance(acceptance_record, dict)
            and acceptance_record.get("acceptedByUserId") == owner_sub
            and acceptance_record.get("evidenceReference") == "ev-smoke-1"
            and bool(acceptance_record.get("acceptedAt"))
        )
        check(
            "acceptance captured with actor, time and evidence",
            acceptance_complete_ok and len(acceptance_list) == 1 and record_ok,
        )
        status, patched = api.request(
            "PATCH",
            f"/projectAcceptance/{acceptance_id}",
            token=owner,
            body={"evidenceReference": "tampered"},
            idempotency_key=_new_idem("acceptance-patch"),
        )
        patch_reason = _reason(patched)
        status2, deleted = api.request(
            "DELETE",
            f"/projectAcceptance/{acceptance_id}",
            token=owner,
            idempotency_key=_new_idem("acceptance-delete"),
        )
        delete_reason = _reason(deleted)
        status3, reread = api.request(
            "GET", f"/projectAcceptance/{acceptance_id}", token=owner
        )
        check(
            "acceptance capture immutable (PATCH/DELETE 409 ImmutableRecord, record unchanged)",
            status == 409
            and patch_reason == "ImmutableRecord"
            and status2 == 409
            and delete_reason == "ImmutableRecord"
            and status3 == 200
            and isinstance(reread, dict)
            and reread.get("evidenceReference") == "ev-smoke-1",
            f"patch={patch_reason} delete={delete_reason}",
        )
        second_capture_ok = False
        if acceptance_item is not None:
            status, second = api.request(
                "POST",
                f"/projectChecklistItem/{acceptance_item['id']}/complete",
                token=owner,
                body={"evidenceReference": "ev-smoke-2"},
                idempotency_key=_new_idem("acceptance-second"),
            )
            second_capture_ok = status == 409 and _reason(second) == "ImmutableRecord"
        status, acceptances_after = api.request(
            "GET",
            f"/projectAcceptance?customerProjectId={checklist_project_id}",
            token=owner,
        )
        check(
            "acceptance cannot be captured twice (409 ImmutableRecord, one record)",
            second_capture_ok
            and isinstance(acceptances_after, list)
            and len(acceptances_after) == 1,
        )
        status, closed = api.request(
            "PATCH",
            f"/customerProject/{checklist_project_id}",
            token=owner,
            body={"state": "closed"},
            idempotency_key=_new_idem("close-main"),
        )
        status_after_close, reread_after = api.request(
            "GET", f"/projectAcceptance/{acceptance_id}", token=owner
        )
        check(
            "closure succeeds with checklist complete + acceptance captured; acceptance retrievable unchanged after closure",
            status == 200
            and isinstance(closed, dict)
            and closed.get("state") == "closed"
            and status_after_close == 200
            and isinstance(reread_after, dict)
            and reread_after.get("evidenceReference") == "ev-smoke-1",
        )

        # ---- 8. overdue scoping per role -------------------------------
        status, pm1_project = api.request(
            "POST",
            "/customerProject",
            token=admin,
            body={
                "customerExternalId": "customer-a",
                "name": "Smoke overdue pm1 project",
            },
            idempotency_key=_new_idem("overdue-pm1-project"),
        )
        pm1_project_id = (
            str(pm1_project["id"])
            if status == 201 and isinstance(pm1_project, dict)
            else ""
        )
        status, assigned = api.request(
            "POST",
            f"/customerProject/{pm1_project_id}/assign",
            token=admin,
            body={"targetOwner": pm1_sub},
            idempotency_key=_new_idem("assign-pm1"),
        )
        check(
            "overdue setup: admin assigns customer-a project to pm-1",
            status == 200
            and isinstance(assigned, dict)
            and assigned.get("ownerUserId") == pm1_sub,
        )
        status, pm2_project = api.request(
            "POST",
            "/customerProject",
            token=admin,
            body={
                "customerExternalId": "customer-b",
                "name": "Smoke overdue pm2 project",
            },
            idempotency_key=_new_idem("overdue-pm2-project"),
        )
        pm2_project_id = (
            str(pm2_project["id"])
            if status == 201 and isinstance(pm2_project, dict)
            else ""
        )
        pm2_owner = (
            pm2_project.get("ownerUserId") if isinstance(pm2_project, dict) else None
        )
        check(
            "overdue setup: matching rule assigns customer-b project to pm-2",
            status == 201 and pm2_owner == pm2_sub,
            f"owner={pm2_owner}",
        )
        past_due = "2020-01-01T00:00:00Z"
        status, pm1_overdue_task = api.request(
            "POST",
            "/projectTask",
            token=pm1,
            body={
                "customerProjectId": pm1_project_id,
                "title": "Smoke overdue pm1 task",
                "dueDate": past_due,
            },
            idempotency_key=_new_idem("overdue-task-pm1"),
        )
        pm1_task_id = (
            str(pm1_overdue_task["id"])
            if status == 201 and isinstance(pm1_overdue_task, dict)
            else ""
        )
        status, pm2_overdue_task = api.request(
            "POST",
            "/projectTask",
            token=pm2,
            body={
                "customerProjectId": pm2_project_id,
                "title": "Smoke overdue pm2 task",
                "dueDate": past_due,
            },
            idempotency_key=_new_idem("overdue-task-pm2"),
        )
        pm2_task_id = (
            str(pm2_overdue_task["id"])
            if status == 201 and isinstance(pm2_overdue_task, dict)
            else ""
        )

        def overdue_ids(token: str) -> tuple[int, list[str], list[dict[str, Any]]]:
            s, body = api.request("GET", "/overdueTask?limit=200", token=token)
            entries = body if isinstance(body, list) else []
            ids = [str(e.get("id")) for e in entries if isinstance(e, dict)]
            return s, ids, entries

        s_pm1, ids_pm1, entries_pm1 = overdue_ids(pm1)
        s_pm2, ids_pm2, _ = overdue_ids(pm2)
        s_pgm, ids_pgm, _ = overdue_ids(pgm)
        s_admin, ids_admin, _ = overdue_ids(admin)
        s_ro, ids_ro, _ = overdue_ids(readonly)
        check(
            "overdue scoping: pm-1 sees own overdue task only, not pm-2's",
            s_pm1 == 200 and pm1_task_id in ids_pm1 and pm2_task_id not in ids_pm1,
        )
        check(
            "overdue scoping: pm-2 sees own overdue task only, not pm-1's",
            s_pm2 == 200 and pm2_task_id in ids_pm2 and pm1_task_id not in ids_pm2,
        )
        check(
            "overdue scoping: program manager sees the supervised union",
            s_pgm == 200 and pm1_task_id in ids_pgm and pm2_task_id in ids_pgm,
        )
        check(
            "overdue scoping: admin sees all",
            s_admin == 200 and pm1_task_id in ids_admin and pm2_task_id in ids_admin,
        )
        check(
            "overdue scoping: internalReadOnly sees all",
            s_ro == 200 and pm1_task_id in ids_ro and pm2_task_id in ids_ro,
        )
        entry_fields_ok = bool(entries_pm1) and all(
            {"id", "customerProjectId", "owner", "dueDate", "daysPastDue"}.issubset(
                entry
            )
            for entry in entries_pm1
            if isinstance(entry, dict)
        )
        check(
            "overdue entries carry task, project, owner, due date and days past due",
            entry_fields_ok,
        )

        # ---- 9. read-only refusal --------------------------------------
        status, ro_queue = api.request("GET", "/unassignedQueue", token=readonly)
        check(
            "read-only refusal: unassigned queue is 403 for internalReadOnly",
            status == 403 and _reason(ro_queue) == "Forbidden",
            f"status={status} reason={_reason(ro_queue)}",
        )
        status, ro_project = api.request(
            "GET", f"/customerProject/{pm1_project_id}", token=readonly
        )
        check(
            "read-only reads any customer's project (200)",
            status == 200 and isinstance(ro_project, dict),
        )
        status, ro_claim = api.request(
            "POST",
            f"/customerProject/{pm1_project_id}/claim",
            token=readonly,
            idempotency_key=_new_idem("ro-claim"),
        )
        check(
            "read-only refusal: claim is 403",
            status == 403 and _reason(ro_claim) == "Forbidden",
        )
        status, ro_ready = api.request(
            "POST",
            f"/customerProject/{pm1_project_id}/readyForExecution",
            token=readonly,
            idempotency_key=_new_idem("ro-ready"),
        )
        check(
            "read-only refusal: readiness mutation is 403",
            status == 403 and _reason(ro_ready) == "Forbidden",
        )
        status, ro_rule = api.request(
            "POST",
            "/projectAssignmentRule",
            token=readonly,
            body={
                "priority": 999,
                "customerExternalId": "customer-a",
                "targetUserId": pm1_sub,
                "active": True,
            },
            idempotency_key=_new_idem("ro-rule"),
        )
        check(
            "read-only refusal: rule maintenance is 403",
            status == 403 and _reason(ro_rule) == "Forbidden",
        )
        status, ro_handoff = api.request(
            "GET",
            f"/projectChecklist?customerProjectId={pm1_project_id}&kind=handoff",
            token=readonly,
        )
        if status == 200 and isinstance(ro_handoff, list) and ro_handoff:
            _status_items, ro_items = api.request(
                "GET",
                f"/projectChecklistItem?projectChecklistId={ro_handoff[0]['id']}",
                token=readonly,
            )
            ro_item = next(
                (
                    item
                    for item in (ro_items if isinstance(ro_items, list) else [])
                    if isinstance(item, dict) and item.get("state") == "open"
                ),
                None,
            )
            if ro_item is not None:
                status, ro_complete = api.request(
                    "POST",
                    f"/projectChecklistItem/{ro_item['id']}/complete",
                    token=readonly,
                    idempotency_key=_new_idem("ro-complete"),
                )
                check(
                    "read-only refusal: checklist completion is 403 and item stays open",
                    status == 403 and _reason(ro_complete) == "Forbidden",
                    f"status={status}",
                )
            else:
                check(
                    "read-only refusal: checklist completion is 403",
                    False,
                    "no open item",
                )
        else:
            check(
                "read-only refusal: checklist completion is 403",
                False,
                "no handoff checklist",
            )

        # ---- 10. AppSync own-channel works / cross-user refused --------
        status, transfer_task = api.request(
            "POST",
            "/projectTask",
            token=pm2,
            body={
                "customerProjectId": pm2_project_id,
                "title": "Smoke channel event task",
            },
            idempotency_key=_new_idem("channel-task"),
        )
        channel_task_id = (
            str(transfer_task["id"])
            if status == 201 and isinstance(transfer_task, dict)
            else ""
        )
        own_sub = api.subscribe(pm1, f"/users/{pm1_sub}/followups")
        status, transferred = api.request(
            "POST",
            f"/projectTask/{channel_task_id}/transfer",
            token=pgm,
            body={"targetOwner": pm1_sub},
            idempotency_key=_new_idem("channel-transfer"),
        )

        def _pm1_event(events: list[dict[str, Any]]) -> bool:
            return any(
                event.get("type") == EVENT_TASK_ASSIGNMENT
                and event.get("subject") in (channel_task_id, None)
                for event in events
            )

        received = own_sub.wait_until(_pm1_event, 60.0)
        check(
            "AppSync own-channel works: pm-1 receives the transfer event on /users/{pm-1}/followups",
            status == 200
            and isinstance(transferred, dict)
            and transferred.get("owner") == pm1_sub
            and own_sub.accepted
            and received,
            f"accepted={own_sub.accepted} refused={own_sub.refused_reason}",
        )
        own_sub.close()
        cross_sub = api.subscribe(
            pm2,
            f"/users/{pm1_sub}/followups",
        )
        check(
            "AppSync cross-user subscription refused: pm-2 cannot subscribe to pm-1's channel",
            cross_sub.accepted is False,
            f"refused={cross_sub.refused_reason}",
        )
        cross_sub.close()

    except (SmokeError, KeyError, TypeError, ValueError) as exc:
        check("smoke run completed without error", False, str(exc))
        return 1
    finally:
        if intake_open:
            try:
                api.restore_order_intake(admin, prior_target_url)
            except SmokeError as exc:
                check(
                    "CPQ simulator targetUrl restored to its prior value",
                    False,
                    str(exc),
                )
            else:
                check(
                    "CPQ simulator targetUrl restored to its prior value",
                    True,
                    f"targetUrl={prior_target_url or 'unset'}",
                )

    if failures:
        print(f"smoke self-check FAILED ({len(failures)} failures)")
        return 1
    return 0


# ---------------------------------------------------------------------------
# Self-check environment + live configuration + CLI
# ---------------------------------------------------------------------------


def self_check() -> int:
    api = FakeSmokeApi()
    env = {
        "admin": "tok-admin",
        "pm1": "tok-pm1",
        "pm2": "tok-pm2",
        "pgm": "tok-pgm",
        "readonly": "tok-ro",
    }
    code = run_smoke(api, env)
    if code != 0:
        return code
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(
            f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")
        )
        if not ok:
            failures.append(name)

    first_put = api.cpq_config_puts[0] if api.cpq_config_puts else {}
    check(
        "self-check: CPQ simulator targetUrl set to ProductOrdering before the submission",
        len(api.cpq_config_puts) >= 2
        and first_put == {"targetUrl": api.product_ordering_url}
        and api.cpq_submissions == 1,
        f"first PUT targetUrl={first_put.get('targetUrl', '')}",
    )
    restored = api.cpq_config.get("targetUrl")
    last_put = api.cpq_config_puts[-1] if api.cpq_config_puts else {}
    check(
        "self-check: CPQ simulator targetUrl restored to the prior value afterwards",
        restored == api.initial_cpq_target_url
        and last_put == {"targetUrl": api.initial_cpq_target_url},
        f"restored targetUrl={restored}",
    )

    reuse_api = FakeSmokeApi()
    existing_project = reuse_api.seed_orderfeed_project("customer-a")
    prior_target = reuse_api.begin_order_intake("tok-admin")
    reused_project = reuse_api.accept_order("tok-admin")
    reuse_api.restore_order_intake("tok-admin", prior_target)
    check(
        "self-check: order leg reuses an existing active unassigned customer-a orderFeed project",
        reused_project == existing_project and len(reuse_api.projects) == 1,
        f"existing={existing_project} returned={reused_project}",
    )
    submission = reuse_api.last_submission
    check(
        "self-check: ProductOrdering acceptance proof holds for the reused-project order",
        submission.get("status") == "completed"
        and isinstance(submission.get("responseStatus"), int)
        and 200 <= submission["responseStatus"] < 300
        and isinstance(submission.get("orderId"), str)
        and bool(submission["orderId"])
        and submission["orderId"] in reuse_api.product_orders,
        f"orderId={submission.get('orderId', '')}",
    )

    source_api = FakeSmokeApi()
    source_api.inject_unrelated_customer_a_project = True
    source_api.begin_order_intake("tok-admin")
    source_project = source_api.accept_order("tok-admin")
    check(
        "self-check: new queue entry is accepted only for an orderFeed project (not a manual project)",
        source_project == source_api.order_projects.get("fake-order-1")
        and source_api.projects[source_project].get("source") == "orderFeed",
        f"returned={source_project} source={source_api.projects.get(source_project, {}).get('source')}",
    )

    def negative_submission(
        override: tuple[int, Any], fragment: str
    ) -> tuple[bool, str]:
        bad_api = FakeSmokeApi()
        bad_api.begin_order_intake("tok-admin")
        bad_api.next_submission_override = override
        try:
            bad_api.accept_order("tok-admin")
        except SmokeError as exc:
            return fragment in str(exc), str(exc)
        return False, "no SmokeError raised"

    for case_name, override, fragment in (
        (
            "CPQ HTTP 400 response",
            (400, {"code": "400", "reason": "InvalidInput"}),
            "CPQ submission returned HTTP 400",
        ),
        (
            "rejected submission status",
            (
                201,
                {"status": "rejected", "responseStatus": 400, "orderId": None},
            ),
            "CPQ submission did not complete",
        ),
        (
            "non-2xx responseStatus",
            (
                201,
                {"status": "completed", "responseStatus": 503, "orderId": "bad-1"},
            ),
            "not accepted by ProductOrdering",
        ),
        (
            "missing orderId",
            (201, {"status": "completed", "responseStatus": 201}),
            "without an orderId",
        ),
    ):
        ok, detail = negative_submission(override, fragment)
        check(
            f"self-check: negative acceptance proof refused — {case_name}",
            ok,
            detail[:200],
        )

    class _FailingOrderSmokeApi(FakeSmokeApi):
        def accept_order(self, token: str) -> str:
            raise SmokeError("injected order-leg failure")

    failure_api = _FailingOrderSmokeApi()
    failure_code = run_smoke(failure_api, env)
    failure_puts = failure_api.cpq_config_puts
    check(
        "self-check: CPQ simulator targetUrl is restored when the order leg fails",
        failure_code == 1
        and len(failure_puts) >= 2
        and failure_puts[0] == {"targetUrl": failure_api.product_ordering_url}
        and failure_puts[-1] == {"targetUrl": failure_api.initial_cpq_target_url}
        and failure_api.cpq_config.get("targetUrl")
        == failure_api.initial_cpq_target_url,
        f"exit={failure_code} restored={failure_api.cpq_config.get('targetUrl')}",
    )

    legacy_api = FakeSmokeApi()
    legacy_project_id = legacy_api.seed_orderfeed_project(
        "customer-a", instantiate=False
    )
    first_code = run_smoke(legacy_api, env)
    owner_after_first = legacy_api.projects[legacy_project_id].get("ownerUserId")
    second_code = run_smoke(legacy_api, env)
    owner_after_second = legacy_api.projects[legacy_project_id].get("ownerUserId")
    fresh_projects = [
        project
        for project in legacy_api.projects.values()
        if project["name"] == FRESH_PROJECT_NAME and project.get("source") == "manual"
    ]
    fresh_kinds_ok = all(
        {
            checklist["kind"]
            for checklist in legacy_api.checklists.values()
            if checklist["customerProjectId"] == project["id"]
        }
        == {"handoff", "closure"}
        for project in fresh_projects
    )
    legacy_checklists = [
        checklist
        for checklist in legacy_api.checklists.values()
        if checklist["customerProjectId"] == legacy_project_id
    ]
    check(
        "self-check: two consecutive smoke runs both pass on the reused legacy orderFeed project",
        first_code == 0
        and second_code == 0
        and legacy_api.order_projects.get("fake-order-1") == legacy_project_id
        and legacy_api.order_projects.get("fake-order-2") == legacy_project_id,
        f"run1={first_code} run2={second_code} legacy={legacy_project_id}",
    )
    check(
        "self-check: reusable orderFeed project stays unassigned across runs and fresh projects carry checklists",
        owner_after_first is None
        and owner_after_second is None
        and len(legacy_checklists) == 0
        and len(fresh_projects) == 2
        and fresh_kinds_ok
        and all(
            project.get("ownerUserId") is not None and project["state"] == "closed"
            for project in fresh_projects
        ),
        f"owner1={owner_after_first} owner2={owner_after_second} fresh={len(fresh_projects)}",
    )

    assignment_event = {
        "type": EVENT_TASK_ASSIGNMENT,
        "source": "project-management",
        "subject": "task-recall-1",
        "data": {
            "projectTaskId": "task-recall-1",
            "customerProjectId": "proj-1",
            "ownerUserId": None,
            "status": "open",
            "action": "recalled",
        },
    }
    state_event = {
        "type": EVENT_TASK_STATE,
        "source": "project-management",
        "subject": "task-recall-1",
        "data": {"taskId": "task-recall-1", "status": "open"},
    }

    def fake_data_frame(events: list[dict[str, Any]], form: str) -> dict[str, Any]:
        if form == "string":
            payload: Any = events[0] if len(events) == 1 else events
            return {"type": "data", "id": "fake-sub", "event": json.dumps(payload)}
        if form == "list":
            return {
                "type": "data",
                "id": "fake-sub",
                "event": [json.dumps(event) for event in events],
            }
        if form == "objects":
            return {"type": "data", "id": "fake-sub", "event": list(events)}
        raise ValueError(form)

    def server_text_frame(frame: dict[str, Any]) -> bytes:
        payload = json.dumps(frame).encode()
        length = len(payload)
        head = bytearray([0x81])
        if length < 126:
            head.append(length)
        elif length < 65536:
            head.append(126)
            head += struct.pack("!H", length)
        else:
            head.append(127)
            head += struct.pack("!Q", length)
        return bytes(head) + payload

    class FrameSocket:
        def __init__(self, frames: list[bytes]) -> None:
            self._buffer = b"".join(frames)
            self.timeout: float | None = None

        def settimeout(self, value: float) -> None:
            self.timeout = value

        def recv(self, size: int) -> bytes:
            if not self._buffer:
                raise TimeoutError()
            chunk = self._buffer[:size]
            self._buffer = self._buffer[size:]
            return chunk

        def sendall(self, data: bytes) -> None:
            del data

        def close(self) -> None:
            pass

    def events_from_frames(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
        subscription = LiveSubscription(
            "fake-token", "/projects/proj-1", "wss://example.invalid/event/realtime"
        )
        subscription.accepted = True
        subscription.sock = FrameSocket([server_text_frame(frame) for frame in frames])
        subscription.wait_until(lambda events: bool(events), 0.3)
        collected = list(subscription.events)
        subscription.sock = None
        return collected

    frame_cases = [
        (
            "self-check: AppSync data frame event as one JSON string is parsed (DEPLOY-07)",
            [fake_data_frame([assignment_event], "string")],
            [assignment_event],
        ),
        (
            "self-check: AppSync data frame event as a JSON string of events is parsed",
            [fake_data_frame([assignment_event, state_event], "string")],
            [assignment_event, state_event],
        ),
        (
            "self-check: AppSync data frame event as an array of JSON strings is parsed",
            [fake_data_frame([assignment_event, state_event], "list")],
            [assignment_event, state_event],
        ),
        (
            "self-check: AppSync data frame malformed event items are ignored",
            [
                {
                    "type": "data",
                    "id": "fake-sub",
                    "event": [json.dumps(assignment_event), "not-json"],
                }
            ],
            [assignment_event],
        ),
        (
            "self-check: AppSync data frame event as a list of objects is parsed",
            [fake_data_frame([assignment_event], "objects")],
            [assignment_event],
        ),
    ]
    for name, frames, expected in frame_cases:
        parsed = events_from_frames(frames)
        check(name, parsed == expected, f"events={len(parsed)}")

    check(
        "self-check: recall check requires the assignment event and accepts the state event when present",
        _recall_assignment_received([assignment_event], "task-recall-1")
        and not _recall_state_received([assignment_event], "task-recall-1")
        and _recall_assignment_received(
            [assignment_event, state_event], "task-recall-1"
        )
        and _recall_state_received([assignment_event, state_event], "task-recall-1"),
        "assignment-only and both-events",
    )

    assignment_only_api = FakeSmokeApi()
    assignment_only_api.emit_recall_state_event = False
    assignment_only_api.appsync_frame_form = "list"
    assignment_only_code = run_smoke(assignment_only_api, env)
    check(
        "self-check: leg 3 passes when the recall carries only the assignment event (m-3409)",
        assignment_only_code == 0,
        f"run_smoke={assignment_only_code}",
    )

    claim_api = FakeSmokeApi()
    claim_api.tokens["tok-pm-nocover"] = {
        "sub": "sub-pm-nocover",
        "roles": {"customerProjectManager"},
        "customers": {"customer-b"},
    }
    claim_api.users["sub-pm-nocover"] = {"id": "sub-pm-nocover", "status": "active"}

    def create_claim_project(name: str) -> str:
        status, body = claim_api.request(
            "POST",
            "/customerProject",
            token="tok-admin",
            body={"customerExternalId": "customer-a", "name": name},
            idempotency_key=_new_idem("claim-project"),
        )
        return str(body["id"]) if status == 201 and isinstance(body, dict) else ""

    owned_project_id = create_claim_project("Claim guard owned project")
    status, owner_response = claim_api.request(
        "POST",
        f"/customerProject/{owned_project_id}/claim",
        token="tok-pm1",
        idempotency_key=_new_idem("claim-guard-owner"),
    )
    check(
        "self-check: unassigned covering PM claim succeeds (200)",
        status == 200
        and isinstance(owner_response, dict)
        and owner_response.get("ownerUserId") == "sub-pm-1",
        f"status={status}",
    )
    status, covering_loser = claim_api.request(
        "POST",
        f"/customerProject/{owned_project_id}/claim",
        token="tok-pm2",
        idempotency_key=_new_idem("claim-guard-covering"),
    )
    check(
        "self-check: covering non-owner PM claiming an owned project gets 409 AlreadyClaimed",
        status == 409 and _reason(covering_loser) == "AlreadyClaimed",
        f"status={status} reason={_reason(covering_loser)}",
    )
    for label, token in (
        ("non-covering PM", "tok-pm-nocover"),
        ("programManager not also an active covering PM", "tok-pgm"),
        ("admin not also an active covering PM", "tok-admin"),
    ):
        status, refusal = claim_api.request(
            "POST",
            f"/customerProject/{owned_project_id}/claim",
            token=token,
            idempotency_key=_new_idem("claim-guard-invalid"),
        )
        check(
            f"self-check: {label} claiming an owned project gets 400 InvalidTarget (not 409/403)",
            status == 400 and _reason(refusal) == "InvalidTarget",
            f"status={status} reason={_reason(refusal)}",
        )
    status, ro_refusal = claim_api.request(
        "POST",
        f"/customerProject/{owned_project_id}/claim",
        token="tok-ro",
        idempotency_key=_new_idem("claim-guard-ro"),
    )
    check(
        "self-check: non-queue role claim gets 403 Forbidden",
        status == 403 and _reason(ro_refusal) == "Forbidden",
        f"status={status} reason={_reason(ro_refusal)}",
    )
    if failures:
        print(f"smoke self-check FAILED ({len(failures)} failures)")
        return 1
    print("smoke checks PASS")
    return 0


def _load_outputs() -> dict[str, Any]:
    if not OUTPUTS_FILE.exists():
        raise ConfigError(
            f"outputs file not found: {OUTPUTS_FILE}. Pass --api-url (and tokens) "
            "or deploy the dev stacks first."
        )
    try:
        data = json.loads(OUTPUTS_FILE.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"outputs file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("outputs file is not a JSON object")
    return data


def _resolve_output_value(outputs: dict[str, Any], key: str, stack: str) -> str | None:
    value = (outputs.get(stack) or {}).get(key)
    return str(value) if value else None


def _sign_in(*, username: str, secret_name: str, client_id: str, region: str) -> str:
    """Programmatic USER_PASSWORD_AUTH sign-in; password read from Secrets
    Manager at run time (never logged, never hard-coded)."""
    import boto3  # type: ignore[import-untyped]  # lazy — self-check never needs boto3

    secretsmanager = boto3.client("secretsmanager", region_name=region)
    try:
        password = str(
            secretsmanager.get_secret_value(SecretId=secret_name)["SecretString"]
        )
    except Exception as exc:
        raise ConfigError(
            f"secret {secret_name} not found — run the 13.4 operator release gate "
            "(seed + deploy) first"
        ) from exc
    cognito = boto3.client("cognito-idp", region_name=region)
    try:
        response = cognito.initiate_auth(
            ClientId=client_id,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": username, "PASSWORD": password},
        )
    except Exception as exc:
        raise ConfigError(
            f"sign-in failed for demo user '{username}' — check the seeded users "
            "or pass the token flags explicitly"
        ) from exc
    token = (response.get("AuthenticationResult") or {}).get("AccessToken")
    if not token:
        raise ConfigError(f"sign-in for '{username}' returned no AccessToken")
    return str(token)


def resolve_tokens(args: Any, outputs: dict[str, Any], region: str) -> dict[str, str]:
    identity = outputs.get(IDENTITY_STACK) or {}
    client_id = str(identity.get("UserPoolClientId", ""))
    values: dict[str, str] = {}
    for key, cli_value in (
        ("admin", args.admin_token),
        ("pm1", args.pm1_token),
        ("pm2", args.pm2_token),
        ("pgm", args.pgm_token),
        ("readonly", args.readonly_token),
    ):
        if cli_value:
            values[key] = cli_value
            continue
        if not client_id:
            raise ConfigError(
                f"{IDENTITY_STACK}.UserPoolClientId missing — pass --{key}-token "
                "or deploy the Identity stack"
            )
        spec = LIVE_USERS[key]
        values[key] = _sign_in(
            username=spec["username"],
            secret_name=spec["secret"],
            client_id=client_id,
            region=region,
        )
    return values


def run_live(args: Any) -> int:
    outputs = _load_outputs()
    api_url = args.api_url or _resolve_pm_api_url(outputs)
    tokens = resolve_tokens(args, outputs, REGION)
    api = LiveSmokeApi(
        api_url=api_url,
        output_values=outputs,
        region=REGION,
        events_url=args.events_url,
    )
    code = run_smoke(api, tokens)
    if code == 0:
        print("smoke checks PASS")
    return code


def _resolve_pm_api_url(outputs: dict[str, Any]) -> str:
    endpoint = _resolve_output_value(outputs, "ApiEndpoint", PM_STACK)
    if not endpoint:
        raise ConfigError(
            f"--api-url is required ({PM_STACK}.ApiEndpoint not found in outputs)"
        )
    return endpoint.rstrip("/") + PM_BASE_PATH


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dev smoke gate for add-pm-assignment-and-checklists"
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="run the smoke legs against an in-process fake API (no network)",
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="project-management API base URL (default: outputs ApiEndpoint + base path)",
    )
    parser.add_argument(
        "--events-url",
        default=None,
        help="AppSync Events realtime/HTTP URL (default: GALAXY_APPSYNC_EVENTS_URL or outputs)",
    )
    parser.add_argument("--admin-token", default=None, help="admin access token")
    parser.add_argument("--pm1-token", default=None, help="pm-1 access token")
    parser.add_argument("--pm2-token", default=None, help="pm-2 access token")
    parser.add_argument("--pgm-token", default=None, help="pgm-1 access token")
    parser.add_argument(
        "--readonly-token", default=None, help="internal-ro-1 access token"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_check:
        return self_check()
    try:
        return run_live(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except SmokeError as exc:
        print(f"smoke failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
