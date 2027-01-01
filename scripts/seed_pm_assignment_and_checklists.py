#!/usr/bin/env python3
"""Demo/test seed for add-pm-assignment-and-checklists (task 11.7).

API-created seed data for the revised spec (design › Configuration › Seed
data and Test design hooks; revised-spec seed obligation). Nothing is
hard-coded in a component or a migration: every row is created through the
delivered identity-access and project-management APIs, idempotently (get-or-
create by natural key — a second run issues no creates and changes nothing).

Seeded data
-----------
- demo users in every role: ``pm-1`` and ``pm-2`` (``customerProjectManager``),
  ``pgm-1`` (``programManager``), ``internal-ro-1`` (``internalReadOnly``) and
  ``admin`` — plus ``pm-deactivated`` as the deactivated target for the
  fail-safe rule scenario (deactivated through ``POST /user/{id}/deactivate``);
- the four TMF672 role rows (``admin``, ``customerProjectManager``,
  ``programManager``, ``internalReadOnly``) via ``/role`` get-or-create, and
  the ``/userRole`` membership for each demo user;
- the handoff template (mandatory mix, priority 1, active) and the **closure
  template whose items include the mandatory ``customerAcceptance`` item**
  (``itemKey = customerAcceptance`` — the template invariant: a closure
  template without it is refused 400 ``ClosureAcceptanceItemRequired``);
- three assignment rules: ``customer-b`` -> ``pm-2`` (matching demo customer),
  a fail-safe rule pointing at the DEACTIVATED ``pm-deactivated`` target, and
  a rule whose target (``pm-1``) does not cover its customer;
- demo supervision: ``pgm-1`` oversees ``pm-1`` and ``pm-2``
  (``/programAssignment``); customer assignments ``pm-1`` -> ``customer-a``,
  ``pm-2`` -> ``customer-a`` and ``customer-b``;
- the **group assignment scenario** (assign-projects-through-user-groups):
  user group "Connectivity PMs" administered by ``pm-1`` with members
  ``pm-2`` (shown by email) and ``pm-noemail``, covering ``customer-b``, and
  "Field Services" administered by ``pm-3`` with member ``pm-2``, covering
  ``customer-a``; the groups are created with ``POST /userGroup`` and their
  memberships with ``POST /userGroupMember``; projects ``proj-1`` unassigned,
  ``proj-2`` assigned to "Connectivity PMs" through ``POST
  /customerProject/{id}/assign`` with ``targetGroupId``, ``proj-3`` assigned
  to ``pm-1`` through ``targetOwner``, a closed project (closure checklist
  completed and customer acceptance captured, then ``state: closed``) and an
  overdue task on ``pm-1``'s project;
- the display-name and eligibility fixtures: ``pm-noemail`` (no recorded name
  and no directory email — displayed by its identifier), ``ops-1`` holding
  only the ``orderOperations`` role and the deactivated ``u-9`` (alongside
  ``pm-deactivated``).

The demo users ``pm-1`` / ``pm-2`` and the admin user are the delivered seeded
users (resolved from the identity-access ``/user`` mirror by email). Any
missing demo user is provisioned through the delivered identity seed mechanism
(Cognito ``AdminCreateUser`` + permanent password in Secrets Manager +
``identity_user`` mirror row) — never hard-coded credentials.

Usage
-----
    python scripts/seed_pm_assignment_and_checklists.py --self-check
    AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py \
        --api-url https://<pm-api>/tmf-api/projectManagement/v5 \
        --identity-api-url https://<identity-api>/tmf-api/identityAccessManagement/v1 \
        --admin-token "$GALAXY_DEMO_ADMIN_TOKEN"

``--self-check`` runs the same seed logic against an in-process fake API (no
network, no AWS) and proves idempotency (second run issues no creates) and the
closure-template invariant (the payload carries a mandatory ``customerAcceptance``
item). Exit 0 = every self-check assertion passed; 1 = failure; 2 = config error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
REGION = os.environ.get("AWS_REGION", "us-east-2")

PM_STACK = "Galaxy-dev-ProjectManagement"
IDENTITY_ACCESS_STACK = "Galaxy-dev-IdentityAccess"
IDENTITY_STACK = "Galaxy-dev-Identity"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

PM_BASE_PATH = "/tmf-api/projectManagement/v5"
IDENTITY_BASE_PATH = "/tmf-api/identityAccessManagement/v1"

ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
FIXTURE_PASSWORD_SECRET = "galaxy/dev/identity/fixture-{username}-password"

CUSTOMER_ACCEPTANCE_KEY = "customerAcceptance"

#: The group-scenario demo projects (natural key: name + customer) and the
#: overdue task seeded for assign-projects-through-user-groups.
UNASSIGNED_PROJECT_NAME = "Demo project 1 - unassigned"
GROUP_QUEUE_PROJECT_NAME = "Demo project 2 - group queue"
OWNED_PROJECT_NAME = "Demo project 3 - owned by pm-1"
CLOSED_PROJECT_NAME = "Demo project 4 - closed"
OVERDUE_TASK_TITLE = "Demo overdue task - confirm site access"
OVERDUE_TASK_DUE_DATE = "2026-12-20T00:00:00Z"
CLOSURE_EVIDENCE_REFERENCE = "demo-seed-closure-evidence"


class SeedError(Exception):
    """A seed step failed (no secret is ever included in the message)."""


class ConfigError(Exception):
    """A usage/configuration problem (exit 2)."""


# ---------------------------------------------------------------------------
# Seed specification (single source of truth for both live and fake runs)
# ---------------------------------------------------------------------------


#: The handoff template: mandatory mix, priority 1, active (design ›
#: Configuration › Seed data: "Confirm access windows", "Collect final
#: drawings", "Sign off site survey").
HANDOFF_TEMPLATE_PAYLOAD: dict[str, Any] = {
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

#: The closure template: MUST include a mandatory item with
#: ``itemKey = customerAcceptance`` (the closure-template invariant; 400
#: ``ClosureAcceptanceItemRequired`` without it). Priority 1, active, so it is
#: the default closure template at project creation.
CLOSURE_TEMPLATE_PAYLOAD: dict[str, Any] = {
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

#: Demo users in every role (the delivered seeded users are resolved by email;
#: missing ones are provisioned through the delivered identity seed mechanism).
#: ``pm-noemail`` has neither a recorded name nor a directory email (the
#: display-name precedence falls back to its identifier); ``ops-1`` holds only
#: ``orderOperations``; ``pm-3`` administers "Field Services"; ``u-9`` is the
#: deactivated assignment/transfer target.
DEMO_USERS: tuple[dict[str, Any], ...] = (
    {
        "username": "admin",
        "cognito_username": "galaxy-admin",
        "email": "admin@galaxy-dev.example",
        "role": "admin",
        "password_secret": ADMIN_PASSWORD_SECRET,
    },
    {
        "username": "pm-1",
        "cognito_username": "pm-1",
        "email": "pm-1@example.internal",
        "role": "customerProjectManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="pm-1"),
    },
    {
        "username": "pm-2",
        "cognito_username": "pm-2",
        "email": "pm-2@example.internal",
        "role": "customerProjectManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="pm-2"),
    },
    {
        "username": "pm-3",
        "cognito_username": "pm-3",
        "email": "pm-3@example.internal",
        "role": "customerProjectManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="pm-3"),
    },
    {
        "username": "pgm-1",
        "cognito_username": "pgm-1",
        "email": "pgm-1@example.internal",
        "role": "programManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="pgm-1"),
    },
    {
        "username": "internal-ro-1",
        "cognito_username": "internal-ro-1",
        "email": "internal-ro-1@example.internal",
        "role": "internalReadOnly",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="internal-ro-1"),
    },
    {
        "username": "ops-1",
        "cognito_username": "ops-1",
        "email": "ops-1@example.internal",
        "role": "orderOperations",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="ops-1"),
    },
    {
        "username": "pm-noemail",
        "cognito_username": "pm-noemail",
        # Neither a recorded name nor a mirrored email: the Cognito pool's
        # required email attribute carries a placeholder, the identity mirror
        # carries NULL (the delivered identity seed convention).
        "email": None,
        "cognito_email": "pm-noemail@example.internal",
        "role": "customerProjectManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="pm-noemail"),
    },
    {
        "username": "pm-deactivated",
        "cognito_username": "pm-deactivated",
        "email": "pm-deactivated@example.internal",
        "role": "customerProjectManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="pm-deactivated"),
    },
    {
        "username": "u-9",
        "cognito_username": "u-9",
        "email": "u-9@example.internal",
        "role": "customerProjectManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="u-9"),
    },
)

#: Users deactivated through ``POST /user/{id}/deactivate`` (get-or-create by
#: status): the fail-safe rule target and the assignment/transfer target.
DEACTIVATED_USERNAMES: tuple[str, ...] = ("pm-deactivated", "u-9")

#: The assignment group scenario (design › Test design hooks › Seed data).
#: "Connectivity PMs" (g-1): admin pm-1 (no coverage from administration),
#: members pm-2 and pm-noemail, covering customer-b. "Field Services" (g-2):
#: admin pm-3, member pm-2, covering customer-a. Membership is added through
#: ``POST /userGroupMember``; a group target is not coverage-filtered, so
#: proj-2 (customer-a) waits in g-1's queue even though g-1 covers customer-b.
GROUP_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "g-1",
        "name": "Connectivity PMs",
        "administratorUsernames": ("pm-1",),
        "memberUsernames": ("pm-2", "pm-noemail"),
        "coveredCustomers": ("customer-b",),
    },
    {
        "key": "g-2",
        "name": "Field Services",
        "administratorUsernames": ("pm-3",),
        "memberUsernames": ("pm-2",),
        "coveredCustomers": ("customer-a",),
    },
)

#: The group-scenario projects (get-or-create by name + customerExternalId).
#: customer-a has no matching assignment rule, so each project starts
#: unassigned and the seed drives its owner through the assignment command.
UNASSIGNED_PROJECT: dict[str, str] = {
    "name": UNASSIGNED_PROJECT_NAME,
    "customerExternalId": "customer-a",
}
GROUP_QUEUE_PROJECT: dict[str, str] = {
    "name": GROUP_QUEUE_PROJECT_NAME,
    "customerExternalId": "customer-a",
}
OWNED_PROJECT: dict[str, str] = {
    "name": OWNED_PROJECT_NAME,
    "customerExternalId": "customer-a",
}
CLOSED_PROJECT: dict[str, str] = {
    "name": CLOSED_PROJECT_NAME,
    "customerExternalId": "customer-a",
}

#: The TMF672 role rows the seed ensures (the camelCase role vocabulary).
ROLES: tuple[tuple[str, str], ...] = (
    (
        "admin",
        "Galaxy admin role (TMF672 role; maps to the adminFullAccess Cedar policy)",
    ),
    (
        "customerProjectManager",
        "Galaxy customer project manager role (TMF672 role)",
    ),
    (
        "programManager",
        "Galaxy program manager role (oversight of supervised project managers)",
    ),
    (
        "internalReadOnly",
        "Galaxy internal read-only role (read across customers, no mutations)",
    ),
    (
        "orderOperations",
        "Galaxy order operations role (TMF672 role; ops-1 holds only this role)",
    ),
)

#: PM -> customer coverage (pm-1 covers customer-a; pm-2 covers customer-a and
#: customer-b so the matching rule and the two-claim race both have valid
#: targets).
CUSTOMER_ASSIGNMENTS: tuple[tuple[str, str], ...] = (
    ("pm-1", "customer-a"),
    ("pm-2", "customer-a"),
    ("pm-2", "customer-b"),
)

#: Demo supervision: pgm-1 oversees pm-1 and pm-2.
SUPERVISION: tuple[tuple[str, str], ...] = (
    ("pgm-1", "pm-1"),
    ("pgm-1", "pm-2"),
)

#: The three assignment rules (priority unique; first match wins).
#:  - priority 10: matches demo customer ``customer-b`` -> pm-2 (covers it);
#:  - priority 20: fail-safe scenario — targets the DEACTIVATED ``pm-deactivated``;
#:  - priority 30: fail-safe scenario — target ``pm-1`` does not cover the rule's
#:    customer ``customer-fail-safe-uncovered``.
#: ``customer-a`` intentionally has NO matching rule so an accepted CPQ order
#: (customer-a) lands in the unassigned queue.
ASSIGNMENT_RULES: tuple[dict[str, Any], ...] = (
    {
        "priority": 10,
        "customerExternalId": "customer-b",
        "targetUsername": "pm-2",
        "active": True,
    },
    {
        "priority": 20,
        "customerExternalId": "customer-fail-safe-deactivated",
        "targetUsername": "pm-deactivated",
        "active": True,
    },
    {
        "priority": 30,
        "customerExternalId": "customer-fail-safe-uncovered",
        "targetUsername": "pm-1",
        "active": True,
    },
)


# ---------------------------------------------------------------------------
# Invariant assertion (used by --self-check and before any closure create)
# ---------------------------------------------------------------------------


def has_mandatory_customer_acceptance(payload: dict[str, Any]) -> bool:
    """True when the closure template payload carries a mandatory
    ``customerAcceptance`` item (the closure-template invariant)."""
    items = payload.get("items")
    if not isinstance(items, list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("mandatory") is True
        and item.get("itemKey") == CUSTOMER_ACCEPTANCE_KEY
        for item in items
    )


def assert_closure_template_payload(payload: dict[str, Any]) -> None:
    """Raise SeedError when the closure payload violates the template
    invariant (400 ``ClosureAcceptanceItemRequired`` on the API)."""
    if payload.get("kind") != "closure":
        raise SeedError("closure template payload must have kind=closure")
    if not has_mandatory_customer_acceptance(payload):
        raise SeedError(
            "closure template payload lacks a mandatory item with "
            f"itemKey={CUSTOMER_ACCEPTANCE_KEY} (ClosureAcceptanceItemRequired)"
        )


# ---------------------------------------------------------------------------
# API transport seam (live HTTP / in-process fake)
# ---------------------------------------------------------------------------


class Api(Protocol):
    """The minimal API surface the seed drives."""

    def request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]: ...


class UserProvisioner(Protocol):
    """Provisions a missing demo user through the delivered seed mechanism."""

    def provision(self, spec: dict[str, Any]) -> tuple[str, bool]: ...


def _new_idempotency_key(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4()}"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _ref_ids(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    return [
        str(item["id"])
        for item in items
        if isinstance(item, dict) and item.get("id") is not None
    ]


def _expect(status: int, body: Any, expected: tuple[int, ...], what: str) -> Any:
    if status not in expected:
        detail = body if isinstance(body, dict) else str(body)
        raise SeedError(f"{what} returned HTTP {status}: {detail}")
    return body


def _query_first(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def _list(api: Api, path: str, token: str) -> list[dict[str, Any]]:
    status, body = api.request("GET", path, token=token)
    _expect(status, body, (200,), f"GET {path}")
    if not isinstance(body, list):
        raise SeedError(f"GET {path} did not return a list (got {type(body).__name__})")
    return [item for item in body if isinstance(item, dict)]


def _close_project(api: Api, token: str, project_id: str) -> int:
    """Close a project through the delivered closure gate: complete every
    mandatory closure checklist item (capturing the customer acceptance as the
    reserved item's evidence) then PATCH ``state: closed``. Returns the number
    of API writes issued."""
    quoted_project = urllib.parse.quote(project_id, safe="")
    checklists = _list(
        api,
        f"/projectChecklist?customerProjectId={quoted_project}&kind=closure",
        token,
    )
    if not checklists:
        raise SeedError(f"project {project_id} has no closure checklist to complete")
    checklist_id = str(checklists[0]["id"])
    items = _list(
        api,
        f"/projectChecklistItem?projectChecklistId="
        f"{urllib.parse.quote(checklist_id, safe='')}",
        token,
    )
    writes = 0
    for item in items:
        if item.get("state") == "complete" or item.get("mandatory") is not True:
            continue
        body: dict[str, Any] | None = None
        if item.get("itemKey") == CUSTOMER_ACCEPTANCE_KEY:
            body = {"evidenceReference": CLOSURE_EVIDENCE_REFERENCE}
        status, completed = api.request(
            "POST",
            f"/projectChecklistItem/{urllib.parse.quote(str(item['id']), safe='')}"
            "/complete",
            token=token,
            body=body,
            idempotency_key=_new_idempotency_key("seed-close-item"),
        )
        _expect(status, completed, (200,), "complete closure checklist item")
        writes += 1
    status, closed = api.request(
        "PATCH",
        f"/customerProject/{quoted_project}",
        token=token,
        body={"state": "closed"},
        idempotency_key=_new_idempotency_key("seed-close-project"),
    )
    _expect(status, closed, (200,), "close project")
    writes += 1
    return writes


# ---------------------------------------------------------------------------
# Seed routine
# ---------------------------------------------------------------------------


def run_seed(
    api: Api,
    directory: UserProvisioner,
    *,
    admin_token: str,
) -> dict[str, Any]:
    """Run the idempotent seed; return a summary with the create counts."""
    creates = {
        "roles": 0,
        "users": 0,
        "user_roles": 0,
        "customer_assignments": 0,
        "supervision": 0,
        "templates": 0,
        "rules": 0,
        "groups": 0,
        "group_members": 0,
        "projects": 0,
        "project_assignments": 0,
        "project_closures": 0,
        "tasks": 0,
    }
    deactivated = 0

    # 1. Roles (TMF672 rows; get-or-create by name).
    role_ids: dict[str, str] = {}
    existing_roles = _list(api, "/role?limit=100", admin_token)
    for name, description in ROLES:
        matches = [role for role in existing_roles if role.get("name") == name]
        if matches:
            role_ids[name] = str(matches[0]["id"])
            continue
        status, body = api.request(
            "POST",
            "/role",
            token=admin_token,
            body={"name": name, "description": description},
            idempotency_key=_new_idempotency_key(f"seed-role-{name}"),
        )
        _expect(status, body, (201, 409), f"create role {name}")
        if status == 201 and isinstance(body, dict) and body.get("id"):
            role_ids[name] = str(body["id"])
            creates["roles"] += 1
        else:
            refreshed = _list(api, "/role?limit=100", admin_token)
            matches = [role for role in refreshed if role.get("name") == name]
            if not matches:
                raise SeedError(f"role {name} could not be resolved after create")
            role_ids[name] = str(matches[0]["id"])

    # 2. Demo users in every role (resolve the delivered seeded users by email;
    #    provision the missing ones through the delivered seed mechanism; a
    #    user with no email — pm-noemail — is resolved by its directory
    #    username through the same get-or-create path).
    users = _list(api, "/user?limit=200", admin_token)
    subs: dict[str, str] = {}
    for spec in DEMO_USERS:
        email = str(spec.get("email") or "").lower()
        match = next(
            (
                user
                for user in users
                if email and str(user.get("email") or "").lower() == email
            ),
            None,
        )
        if match is not None:
            subs[spec["username"]] = str(match["id"])
            continue
        sub, created = directory.provision(spec)
        subs[spec["username"]] = sub
        if created:
            creates["users"] += 1
        users.append({"id": sub, "email": spec.get("email"), "status": "active"})

    # 3. userRole membership for each demo user (create if absent; 409 = exists).
    user_roles = _list(api, "/userRole?limit=200", admin_token)
    for spec in DEMO_USERS:
        username = spec["username"]
        sub = subs[username]
        role_name = spec["role"]
        role_id = role_ids[role_name]
        held = any(
            isinstance(entry.get("user"), dict)
            and str(entry["user"].get("id")) == sub
            and isinstance(entry.get("role"), dict)
            and str(entry["role"].get("id")) == role_id
            for entry in user_roles
        )
        if held:
            continue
        status, body = api.request(
            "POST",
            "/userRole",
            token=admin_token,
            body={"user": {"id": sub}, "role": {"id": role_id}},
            idempotency_key=_new_idempotency_key(f"seed-user-role-{username}"),
        )
        _expect(status, body, (201, 409), f"assign role {role_name} to {username}")
        if status == 201:
            creates["user_roles"] += 1
            if isinstance(body, dict):
                user_roles.append(body)

    # 4. Customer assignments (problem space coverage).
    assignments = _list(api, "/customerAssignment?limit=200", admin_token)
    for username, customer in CUSTOMER_ASSIGNMENTS:
        sub = subs[username]
        exists = any(
            isinstance(entry.get("user"), dict)
            and str(entry["user"].get("id")) == sub
            and isinstance(entry.get("customer"), dict)
            and str(entry["customer"].get("id")) == customer
            for entry in assignments
        )
        if exists:
            continue
        status, body = api.request(
            "POST",
            "/customerAssignment",
            token=admin_token,
            body={"user": {"id": sub}, "customer": {"id": customer}},
            idempotency_key=_new_idempotency_key(f"seed-cust-{username}-{customer}"),
        )
        _expect(status, body, (201, 409), f"assign {username} to {customer}")
        if status == 201:
            creates["customer_assignments"] += 1
            if isinstance(body, dict):
                assignments.append(body)

    # 5. Deactivate the fail-safe and assignment targets (idempotent; GET
    #    shows the current status so a re-run issues no write).
    for username in DEACTIVATED_USERNAMES:
        deactivated_sub = subs[username]
        quoted = urllib.parse.quote(deactivated_sub, safe="")
        status, body = api.request("GET", f"/user/{quoted}", token=admin_token)
        _expect(status, body, (200,), f"read target user {username}")
        current_status = body.get("status") if isinstance(body, dict) else None
        if current_status == "disabled":
            continue
        status, body = api.request(
            "POST",
            f"/user/{quoted}/deactivate",
            token=admin_token,
            idempotency_key=_new_idempotency_key(f"seed-deactivate-{username}"),
        )
        _expect(status, body, (200, 409), f"deactivate target user {username}")
        if status == 200:
            deactivated += 1

    # 6. Checklist templates (get-or-create by kind + name; closure payload
    #    must carry the mandatory customerAcceptance item).
    assert_closure_template_payload(CLOSURE_TEMPLATE_PAYLOAD)
    templates = _list(api, "/projectChecklistTemplate?limit=200", admin_token)
    for payload in (HANDOFF_TEMPLATE_PAYLOAD, CLOSURE_TEMPLATE_PAYLOAD):
        existing = next(
            (
                template
                for template in templates
                if template.get("kind") == payload["kind"]
                and template.get("name") == payload["name"]
            ),
            None,
        )
        if existing is not None:
            continue
        status, body = api.request(
            "POST",
            "/projectChecklistTemplate",
            token=admin_token,
            body=payload,
            idempotency_key=_new_idempotency_key(f"seed-template-{payload['kind']}"),
        )
        _expect(status, body, (201,), f"create {payload['kind']} template")
        creates["templates"] += 1
        if isinstance(body, dict):
            templates.append(body)

    # 7. Assignment rules (get-or-create by natural key; target resolved to sub).
    rules = _list(api, "/projectAssignmentRule?limit=200", admin_token)
    for rule in ASSIGNMENT_RULES:
        target_sub = subs[rule["targetUsername"]]
        existing = next(
            (
                item
                for item in rules
                if item.get("priority") == rule["priority"]
                and item.get("customerExternalId") == rule["customerExternalId"]
                and item.get("targetUserId") == target_sub
            ),
            None,
        )
        if existing is not None:
            continue
        status, body = api.request(
            "POST",
            "/projectAssignmentRule",
            token=admin_token,
            body={
                "priority": rule["priority"],
                "customerExternalId": rule["customerExternalId"],
                "targetUserId": target_sub,
                "active": rule["active"],
            },
            idempotency_key=_new_idempotency_key(f"seed-rule-{rule['priority']}"),
        )
        _expect(status, body, (201, 409), f"create rule priority {rule['priority']}")
        if status == 201:
            creates["rules"] += 1
            if isinstance(body, dict):
                rules.append(body)

    # 8. Demo supervision: pgm-1 -> pm-1, pm-2 (admin-only, idempotent).
    supervision = _list(api, "/programAssignment?limit=200", admin_token)
    for pgm_username, pm_username in SUPERVISION:
        pgm_sub = subs[pgm_username]
        pm_sub = subs[pm_username]
        exists = any(
            isinstance(entry.get("programManager"), dict)
            and str(entry["programManager"].get("id")) == pgm_sub
            and isinstance(entry.get("projectManager"), dict)
            and str(entry["projectManager"].get("id")) == pm_sub
            for entry in supervision
        )
        if exists:
            continue
        status, body = api.request(
            "POST",
            "/programAssignment",
            token=admin_token,
            body={
                "programManager": {"id": pgm_sub},
                "projectManager": {"id": pm_sub},
            },
            idempotency_key=_new_idempotency_key(
                f"seed-supervision-{pgm_username}-{pm_username}"
            ),
        )
        _expect(status, body, (201, 409), f"assign {pm_username} to {pgm_username}")
        if status == 201:
            creates["supervision"] += 1
            if isinstance(body, dict):
                supervision.append(body)

    # 9. User groups (get-or-create by name; members added through
    #    POST /userGroupMember; admins and covered customers converge only when
    #    they differ so a re-run issues no write).
    groups = _list(api, "/userGroup?limit=200", admin_token)
    group_ids: dict[str, str] = {}
    for spec in GROUP_SPECS:
        admin_ids = [subs[name] for name in spec["administratorUsernames"]]
        member_ids = [subs[name] for name in spec["memberUsernames"]]
        customer_ids = list(spec["coveredCustomers"])
        group = next((g for g in groups if str(g.get("name")) == spec["name"]), None)
        if group is None:
            status, body = api.request(
                "POST",
                "/userGroup",
                token=admin_token,
                body={
                    "name": spec["name"],
                    "administrators": [{"id": a} for a in admin_ids],
                    "members": [],
                    "coveredCustomers": [{"id": c} for c in customer_ids],
                },
                idempotency_key=_new_idempotency_key(f"seed-group-{spec['key']}"),
            )
            _expect(status, body, (201, 409), f"create user group {spec['name']}")
            if status == 201 and isinstance(body, dict) and body.get("id"):
                group = body
                groups.append(body)
                creates["groups"] += 1
            else:
                refreshed = _list(api, "/userGroup?limit=200", admin_token)
                group = next(
                    (g for g in refreshed if str(g.get("name")) == spec["name"]),
                    None,
                )
                if group is None:
                    raise SeedError(
                        f"user group {spec['name']} could not be resolved after create"
                    )
        group_id = str(group["id"])
        group_ids[spec["key"]] = group_id
        current_admins = {
            str(a.get("id"))
            for a in (group.get("administrators") or [])
            if isinstance(a, dict)
        }
        current_customers = {
            str(c.get("id"))
            for c in (group.get("coveredCustomers") or [])
            if isinstance(c, dict)
        }
        if current_admins != set(admin_ids) or current_customers != set(customer_ids):
            status, body = api.request(
                "PATCH",
                f"/userGroup/{urllib.parse.quote(group_id, safe='')}",
                token=admin_token,
                body={
                    "administrators": [{"id": a} for a in admin_ids],
                    "coveredCustomers": [{"id": c} for c in customer_ids],
                },
                idempotency_key=_new_idempotency_key(
                    f"seed-group-update-{spec['key']}"
                ),
            )
            _expect(status, body, (200,), f"update user group {spec['name']}")
            if isinstance(body, dict):
                group = body
        existing_members = {
            str(m["user"]["id"])
            for m in (group.get("members") or [])
            if isinstance(m, dict) and isinstance(m.get("user"), dict)
        }
        for member_sub in member_ids:
            if member_sub in existing_members:
                continue
            status, body = api.request(
                "POST",
                "/userGroupMember",
                token=admin_token,
                body={"group": {"id": group_id}, "user": {"id": member_sub}},
                idempotency_key=_new_idempotency_key(
                    f"seed-group-member-{spec['key']}-{member_sub}"
                ),
            )
            _expect(status, body, (201, 409), f"add member to {spec['name']}")
            if status == 201:
                creates["group_members"] += 1
                existing_members.add(member_sub)
                if isinstance(body, dict):
                    group.setdefault("members", []).append(
                        {
                            "id": body.get("id"),
                            "@type": "UserGroupMember",
                            "href": body.get("href"),
                            "user": {"id": member_sub},
                            "displayName": body.get("displayName"),
                        }
                    )

    # 10. Group-scenario projects (get-or-create by name + customerExternalId;
    #     each starts unassigned — customer-a has no matching assignment rule —
    #     and the seed drives its owner through the assignment command).
    projects = _list(api, "/customerProject?limit=200", admin_token)

    def _local_project(spec: dict[str, str]) -> dict[str, Any]:
        return next(
            (
                p
                for p in projects
                if p.get("name") == spec["name"]
                and p.get("customerExternalId") == spec["customerExternalId"]
            ),
            {},
        )

    def _ensure_project(spec: dict[str, str], key: str) -> dict[str, Any]:
        existing = _local_project(spec)
        if existing:
            return existing
        status, body = api.request(
            "POST",
            "/customerProject",
            token=admin_token,
            body={
                "customerExternalId": spec["customerExternalId"],
                "name": spec["name"],
            },
            idempotency_key=_new_idempotency_key(f"seed-project-{key}"),
        )
        _expect(status, body, (201,), f"create project {spec['name']}")
        if not isinstance(body, dict) or not body.get("id"):
            raise SeedError(f"project {spec['name']} was created without an id")
        creates["projects"] += 1
        projects.append(body)
        return body

    def _assign_project(
        project: dict[str, Any],
        body: dict[str, Any],
        *,
        key: str,
        what: str,
    ) -> dict[str, Any]:
        status, updated = api.request(
            "POST",
            f"/customerProject/{urllib.parse.quote(str(project['id']), safe='')}"
            "/assign",
            token=admin_token,
            body=body,
            idempotency_key=_new_idempotency_key(key),
        )
        _expect(status, updated, (200,), what)
        if not isinstance(updated, dict):
            raise SeedError(f"{what} returned no project")
        creates["project_assignments"] += 1
        for index, existing in enumerate(projects):
            if existing.get("id") == project.get("id"):
                projects[index] = updated
                break
        else:
            projects.append(updated)
        return updated

    _ensure_project(UNASSIGNED_PROJECT, "unassigned")

    group_queue_project = _ensure_project(GROUP_QUEUE_PROJECT, "group-queue")
    g1_id = group_ids["g-1"]
    if str(group_queue_project.get("ownerGroupId") or "") != g1_id:
        group_queue_project = _assign_project(
            group_queue_project,
            {"targetGroupId": g1_id},
            key="seed-assign-group-queue",
            what="assign project to Connectivity PMs",
        )

    owned_project = _ensure_project(OWNED_PROJECT, "owned")
    pm1_sub = subs["pm-1"]
    if str(owned_project.get("ownerUserId") or "") != pm1_sub or owned_project.get(
        "ownerGroupId"
    ):
        owned_project = _assign_project(
            owned_project,
            {"targetOwner": pm1_sub},
            key="seed-assign-owned",
            what="assign project to pm-1",
        )

    closed_project = _ensure_project(CLOSED_PROJECT, "closed")
    if closed_project.get("state") != "closed":
        creates["project_closures"] += _close_project(
            api, admin_token, str(closed_project["id"])
        )

    # 11. Overdue task on pm-1's project (get-or-create by title + project).
    tasks = _list(api, "/projectTask?limit=200", admin_token)
    overdue_existing = next(
        (
            t
            for t in tasks
            if t.get("title") == OVERDUE_TASK_TITLE
            and str(t.get("customerProjectId")) == str(owned_project.get("id"))
        ),
        None,
    )
    if overdue_existing is None:
        status, body = api.request(
            "POST",
            "/projectTask",
            token=admin_token,
            body={
                "customerProjectId": str(owned_project["id"]),
                "title": OVERDUE_TASK_TITLE,
                "owner": pm1_sub,
                "dueDate": OVERDUE_TASK_DUE_DATE,
                "status": "open",
            },
            idempotency_key=_new_idempotency_key("seed-overdue-task"),
        )
        _expect(status, body, (201,), "create overdue task")
        creates["tasks"] += 1

    total_creates = sum(creates.values())
    return {
        "creates": total_creates,
        "creates_by_kind": creates,
        "deactivated": deactivated,
        "subs": subs,
    }


# ---------------------------------------------------------------------------
# In-process fake API + directory (--self-check, no network / no AWS)
# ---------------------------------------------------------------------------


class FakeApi:
    """A minimal in-process fake of the identity-access + project-management
    seed endpoints: enough to drive ``run_seed`` and prove idempotency."""

    def __init__(self) -> None:
        self.roles: list[dict[str, Any]] = []
        # The delivered identity seed's users (mirror rows: admin + fixtures).
        self.users: list[dict[str, Any]] = [
            {
                "id": "sub-admin",
                "email": "admin@galaxy-dev.example",
                "status": "active",
            },
            {"id": "sub-pm-1", "email": "pm-1@example.internal", "status": "active"},
            {"id": "sub-pm-2", "email": "pm-2@example.internal", "status": "active"},
            {"id": "sub-pm-3", "email": "pm-3@example.internal", "status": "active"},
            {"id": "sub-ops-1", "email": "ops-1@example.internal", "status": "active"},
            {"id": "sub-pm-noemail", "email": None, "status": "active"},
        ]
        self.user_roles: list[dict[str, Any]] = []
        self.customer_assignments: list[dict[str, Any]] = []
        self.program_assignments: list[dict[str, Any]] = []
        self.templates: list[dict[str, Any]] = []
        self.rules: list[dict[str, Any]] = []
        self.groups: list[dict[str, Any]] = []
        self.projects: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        self.checklists: list[dict[str, Any]] = []
        self.checklist_items: list[dict[str, Any]] = []
        self.acceptances: list[dict[str, Any]] = []
        self.created_templates: list[dict[str, Any]] = []
        self.created_rules: list[dict[str, Any]] = []
        self.writes_issued = 0
        self._admin_token = "admin-token"

    # -- helpers ----------------------------------------------------------

    def _find_role_by_id(self, role_id: str) -> dict[str, Any] | None:
        return next((r for r in self.roles if r["id"] == role_id), None)

    def _user_holds_role(self, sub: str, role_name: str) -> bool:
        role = next((r for r in self.roles if r["name"] == role_name), None)
        if role is None:
            return False
        return any(
            ur["user"]["id"] == sub and ur["role"]["id"] == role["id"]
            for ur in self.user_roles
        )

    def _role_names(self, sub: str) -> set[str]:
        return {
            str(role["name"])
            for role in self.roles
            if any(
                ur["user"]["id"] == sub and ur["role"]["id"] == role["id"]
                for ur in self.user_roles
            )
        }

    def _user_by_id(self, sub: str) -> dict[str, Any] | None:
        return next((u for u in self.users if u["id"] == sub), None)

    def _display_name(self, user: dict[str, Any]) -> str:
        recorded = str(user.get("display_name") or "").strip()
        if recorded:
            return recorded
        email = str(user.get("email") or "").strip()
        if email:
            return email
        return str(user["id"])

    def _public_user(self, user: dict[str, Any]) -> dict[str, Any]:
        groups = [
            {"id": g["id"], "name": g["name"]}
            for g in self.groups
            if any(m["user"]["id"] == user["id"] for m in g.get("members", []))
        ]
        return {
            "id": user["id"],
            "email": user.get("email"),
            "status": user.get("status"),
            "displayName": self._display_name(user),
            "userGroups": groups,
        }

    def _group_by_id(self, group_id: str) -> dict[str, Any] | None:
        return next((g for g in self.groups if g["id"] == group_id), None)

    def _project_by_id(self, project_id: str) -> dict[str, Any] | None:
        return next((p for p in self.projects if p["id"] == project_id), None)

    def _acceptance_for(self, project_id: str) -> dict[str, Any] | None:
        return next(
            (a for a in self.acceptances if a["customerProjectId"] == project_id),
            None,
        )

    def _member_entry(self, group_id: str, user: dict[str, Any]) -> dict[str, Any]:
        entry_id = str(uuid.uuid4())
        return {
            "id": entry_id,
            "href": f"{IDENTITY_BASE_PATH}/userGroupMember/{entry_id}",
            "@type": "UserGroupMember",
            "group": {"id": group_id},
            "user": {"id": user["id"]},
            "displayName": self._display_name(user),
            "addedAt": _now_iso(),
        }

    def _covers_customer(self, sub: str, customer: str) -> bool:
        if any(
            ca["user"]["id"] == sub and ca["customer"]["id"] == customer
            for ca in self.customer_assignments
        ):
            return True
        for group in self.groups:
            customers = {str(c["id"]) for c in group.get("coveredCustomers", [])}
            if customer in customers and any(
                m["user"]["id"] == sub for m in group.get("members", [])
            ):
                return True
        return False

    def _instantiate_checklists(self, project: dict[str, Any]) -> None:
        for kind in ("handoff", "closure"):
            matching = [
                tpl
                for tpl in self.templates
                if tpl.get("kind") == kind and tpl.get("active", True)
            ]
            if not matching:
                continue
            template = min(matching, key=lambda tpl: tpl.get("priority", 0))
            checklist_id = str(uuid.uuid4())
            self.checklists.append(
                {
                    "id": checklist_id,
                    "href": f"{PM_BASE_PATH}/projectChecklist/{checklist_id}",
                    "@type": "ProjectChecklist",
                    "customerProjectId": project["id"],
                    "kind": kind,
                    "templateId": template["id"],
                    "createdDate": _now_iso(),
                }
            )
            for item in template.get("items", []):
                item_id = str(uuid.uuid4())
                self.checklist_items.append(
                    {
                        "id": item_id,
                        "href": f"{PM_BASE_PATH}/projectChecklistItem/{item_id}",
                        "@type": "ProjectChecklistItem",
                        "projectChecklistId": checklist_id,
                        "itemKey": item.get("itemKey"),
                        "label": item.get("label"),
                        "mandatory": bool(item.get("mandatory")),
                        "state": "open",
                        "assignedToUserId": None,
                        "completedByUserId": None,
                        "completedAt": None,
                    }
                )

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

        if token != self._admin_token:
            return 401, {"code": "401", "reason": "Unauthorized"}
        if method in ("POST", "PATCH", "DELETE"):
            self.writes_issued += 1

        # ---- roles ------------------------------------------------------
        if segs == ["role"]:
            if method == "GET":
                return 200, list(self.roles)
            if method == "POST":
                name = str((body or {}).get("name", ""))
                if not name:
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if any(r["name"] == name for r in self.roles):
                    return 409, {"code": "409", "reason": "Conflict"}
                role = {
                    "id": str(uuid.uuid4()),
                    "name": name,
                    "description": (body or {}).get("description"),
                }
                self.roles.append(role)
                return 201, role

        # ---- users ------------------------------------------------------
        if segs == ["user"] and method == "GET":
            return 200, [self._public_user(u) for u in self.users]
        if len(segs) == 2 and segs[0] == "user" and method == "GET":
            match = self._user_by_id(segs[1])
            return (
                (200, self._public_user(match))
                if match
                else (404, {"code": "404", "reason": "NotFound"})
            )
        if (
            len(segs) == 3
            and segs[0] == "user"
            and segs[2] == "deactivate"
            and method == "POST"
        ):
            match = next((u for u in self.users if u["id"] == segs[1]), None)
            if match is None:
                return 404, {"code": "404", "reason": "NotFound"}
            if match["status"] == "disabled":
                return 409, {"code": "409", "reason": "Conflict"}
            match["status"] = "disabled"
            return 200, dict(match)

        # ---- userRole ---------------------------------------------------
        if segs == ["userRole"]:
            if method == "GET":
                user_filter = _query_first(query, "user")
                items = [
                    ur
                    for ur in self.user_roles
                    if user_filter is None or ur["user"]["id"] == user_filter
                ]
                return 200, items
            if method == "POST":
                payload = body or {}
                sub = str((payload.get("user") or {}).get("id", ""))
                role_id = str((payload.get("role") or {}).get("id", ""))
                if (
                    not any(u["id"] == sub for u in self.users)
                    or self._find_role_by_id(role_id) is None
                ):
                    return 404, {"code": "404", "reason": "NotFound"}
                if any(
                    ur["user"]["id"] == sub and ur["role"]["id"] == role_id
                    for ur in self.user_roles
                ):
                    return 409, {"code": "409", "reason": "Conflict"}
                entry = {
                    "id": str(uuid.uuid4()),
                    "user": {"id": sub},
                    "role": {"id": role_id},
                }
                self.user_roles.append(entry)
                return 201, entry

        # ---- customerAssignment ----------------------------------------
        if segs == ["customerAssignment"]:
            if method == "GET":
                user_filter = _query_first(query, "user")
                items = [
                    ca
                    for ca in self.customer_assignments
                    if user_filter is None or ca["user"]["id"] == user_filter
                ]
                return 200, items
            if method == "POST":
                payload = body or {}
                sub = str((payload.get("user") or {}).get("id", ""))
                customer = str((payload.get("customer") or {}).get("id", ""))
                if customer not in ("customer-a", "customer-b"):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if any(
                    ca["user"]["id"] == sub and ca["customer"]["id"] == customer
                    for ca in self.customer_assignments
                ):
                    return 409, {"code": "409", "reason": "Conflict"}
                entry = {
                    "id": str(uuid.uuid4()),
                    "user": {"id": sub},
                    "customer": {"id": customer},
                }
                self.customer_assignments.append(entry)
                return 201, entry

        # ---- programAssignment -----------------------------------------
        if segs == ["programAssignment"]:
            if method == "GET":
                pgm_filter = _query_first(query, "programManager")
                items = [
                    pa
                    for pa in self.program_assignments
                    if pgm_filter is None or pa["programManager"]["id"] == pgm_filter
                ]
                return 200, items
            if method == "POST":
                payload = body or {}
                pgm = str((payload.get("programManager") or {}).get("id", ""))
                pm = str((payload.get("projectManager") or {}).get("id", ""))
                pgm_user = next((u for u in self.users if u["id"] == pgm), None)
                pm_user = next((u for u in self.users if u["id"] == pm), None)
                if (
                    pgm_user is None
                    or pgm_user["status"] != "active"
                    or pm_user is None
                    or pm_user["status"] != "active"
                    or not self._user_holds_role(pm, "customerProjectManager")
                ):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if any(
                    pa["programManager"]["id"] == pgm
                    and pa["projectManager"]["id"] == pm
                    for pa in self.program_assignments
                ):
                    return 409, {"code": "409", "reason": "Conflict"}
                entry = {
                    "id": str(uuid.uuid4()),
                    "programManager": {"id": pgm},
                    "projectManager": {"id": pm},
                }
                self.program_assignments.append(entry)
                return 201, entry

        # ---- projectChecklistTemplate ---------------------------------
        if segs == ["projectChecklistTemplate"]:
            if method == "GET":
                kind_filter = _query_first(query, "kind")
                items = [
                    tpl
                    for tpl in self.templates
                    if kind_filter is None or tpl.get("kind") == kind_filter
                ]
                return 200, items
            if method == "POST":
                payload = body or {}
                kind = payload.get("kind")
                if kind not in ("handoff", "closure"):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if kind == "closure" and not has_mandatory_customer_acceptance(payload):
                    return 400, {
                        "code": "400",
                        "reason": "ClosureAcceptanceItemRequired",
                        "message": "closure template needs mandatory customerAcceptance",
                    }
                template = {
                    "id": str(uuid.uuid4()),
                    "kind": kind,
                    "name": payload.get("name"),
                    "priority": payload.get("priority", 0),
                    "active": payload.get("active", True),
                    "items": [dict(item) for item in payload.get("items", [])],
                }
                self.templates.append(template)
                self.created_templates.append(dict(payload))
                return 201, template

        # ---- userGroup --------------------------------------------------
        if segs == ["userGroup"]:
            if method == "GET":
                return 200, list(self.groups)
            if method == "POST":
                payload = body or {}
                name = str(payload.get("name", "")).strip()
                if not name:
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if any(
                    str(g.get("name", "")).casefold() == name.casefold()
                    for g in self.groups
                ):
                    return 409, {"code": "409", "reason": "Conflict"}
                admin_ids = _ref_ids(payload.get("administrators"))
                member_ids = _ref_ids(payload.get("members"))
                customer_ids = _ref_ids(payload.get("coveredCustomers"))
                if not admin_ids or any(
                    self._user_by_id(a) is None
                    or self._user_by_id(a)["status"] != "active"
                    for a in admin_ids
                ):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if any(
                    self._user_by_id(m) is None
                    or self._user_by_id(m)["status"] != "active"
                    for m in member_ids
                ):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if any(c not in ("customer-a", "customer-b") for c in customer_ids):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                group_id = str(uuid.uuid4())
                group = {
                    "id": group_id,
                    "href": f"{IDENTITY_BASE_PATH}/userGroup/{group_id}",
                    "@type": "UserGroup",
                    "name": name,
                    "administrators": [{"id": a} for a in admin_ids],
                    "members": [
                        self._member_entry(group_id, self._user_by_id(m) or {})
                        for m in member_ids
                    ],
                    "coveredCustomers": [{"id": c} for c in customer_ids],
                    "createdAt": _now_iso(),
                    "updatedAt": _now_iso(),
                }
                self.groups.append(group)
                return 201, group
        if len(segs) == 2 and segs[0] == "userGroup":
            group = self._group_by_id(segs[1])
            if group is None:
                return 404, {"code": "404", "reason": "NotFound"}
            if method == "GET":
                return 200, group
            if method == "PATCH":
                payload = body or {}
                if any(value is None for value in payload.values()):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if "name" in payload:
                    new_name = str(payload["name"]).strip()
                    if not new_name:
                        return 400, {"code": "400", "reason": "InvalidInput"}
                    if any(
                        g is not group
                        and str(g["name"]).casefold() == new_name.casefold()
                        for g in self.groups
                    ):
                        return 409, {"code": "409", "reason": "Conflict"}
                    group["name"] = new_name
                if "administrators" in payload:
                    admin_ids = _ref_ids(payload["administrators"])
                    if not admin_ids:
                        return 409, {"code": "409", "reason": "Conflict"}
                    if any(
                        self._user_by_id(a) is None
                        or self._user_by_id(a)["status"] != "active"
                        for a in admin_ids
                    ):
                        return 400, {"code": "400", "reason": "InvalidInput"}
                    group["administrators"] = [{"id": a} for a in admin_ids]
                if "members" in payload:
                    member_ids = _ref_ids(payload["members"])
                    if any(
                        self._user_by_id(m) is None
                        or self._user_by_id(m)["status"] != "active"
                        for m in member_ids
                    ):
                        return 400, {"code": "400", "reason": "InvalidInput"}
                    group["members"] = [
                        self._member_entry(group["id"], self._user_by_id(m) or {})
                        for m in member_ids
                    ]
                if "coveredCustomers" in payload:
                    customer_ids = _ref_ids(payload["coveredCustomers"])
                    if any(c not in ("customer-a", "customer-b") for c in customer_ids):
                        return 400, {"code": "400", "reason": "InvalidInput"}
                    group["coveredCustomers"] = [{"id": c} for c in customer_ids]
                group["updatedAt"] = _now_iso()
                return 200, group

        # ---- userGroupMember -------------------------------------------
        if segs == ["userGroupMember"] and method == "POST":
            payload = body or {}
            group_id = str((payload.get("group") or {}).get("id", ""))
            user_id = str((payload.get("user") or {}).get("id", ""))
            group = self._group_by_id(group_id)
            if group is None:
                return 404, {"code": "404", "reason": "NotFound"}
            user = self._user_by_id(user_id)
            if user is None or user["status"] != "active":
                return 400, {"code": "400", "reason": "InvalidInput"}
            if any(m["user"]["id"] == user_id for m in group["members"]):
                return 409, {"code": "409", "reason": "Conflict"}
            entry = self._member_entry(group_id, user)
            group["members"].append(entry)
            group["updatedAt"] = _now_iso()
            return 201, entry

        # ---- projectAssignmentRule ------------------------------------
        if segs == ["projectAssignmentRule"]:
            if method == "GET":
                return 200, list(self.rules)
            if method == "POST":
                payload = body or {}
                priority = payload.get("priority")
                if any(rule.get("priority") == priority for rule in self.rules):
                    return 409, {"code": "409", "reason": "Conflict"}
                rule = {
                    "id": str(uuid.uuid4()),
                    "priority": priority,
                    "customerExternalId": payload.get("customerExternalId"),
                    "targetUserId": payload.get("targetUserId"),
                    "targetGroupId": payload.get("targetGroupId"),
                    "active": payload.get("active", True),
                }
                self.rules.append(rule)
                self.created_rules.append(dict(payload))
                return 201, rule

        # ---- customerProject --------------------------------------------
        if segs == ["customerProject"]:
            if method == "GET":
                items = list(self.projects)
                customer_filter = _query_first(query, "customerExternalId")
                state_filter = _query_first(query, "state")
                group_filter = _query_first(query, "ownerGroupId")
                if customer_filter is not None:
                    items = [
                        p
                        for p in items
                        if p.get("customerExternalId") == customer_filter
                    ]
                if state_filter is not None:
                    items = [p for p in items if p.get("state") == state_filter]
                if group_filter is not None:
                    items = [p for p in items if p.get("ownerGroupId") == group_filter]
                return 200, items
            if method == "POST":
                payload = body or {}
                customer = str(payload.get("customerExternalId", ""))
                name = str(payload.get("name", ""))
                if not customer.strip() or not name.strip():
                    return 400, {"code": "400", "reason": "InvalidInput"}
                allowed = {
                    "customerExternalId",
                    "name",
                    "description",
                    "handoffTemplateId",
                    "closureTemplateId",
                }
                if any(key not in allowed for key in payload):
                    return 400, {"code": "400", "reason": "InvalidInput"}
                project_id = str(uuid.uuid4())
                project = {
                    "id": project_id,
                    "href": f"{PM_BASE_PATH}/customerProject/{project_id}",
                    "@type": "CustomerProject",
                    "name": name,
                    "customerExternalId": customer,
                    "state": "active",
                    "source": "manual",
                    "ownerUserId": None,
                    "ownerGroupId": None,
                    "ownerGroupName": None,
                    "ownerDisplayName": None,
                    "executionReadiness": "pending",
                    "createdDate": _now_iso(),
                    "lastUpdated": _now_iso(),
                }
                self.projects.append(project)
                self._instantiate_checklists(project)
                return 201, project
        if (
            len(segs) == 2
            and segs[0] == "customerProject"
            and method in ("GET", "PATCH")
        ):
            project = self._project_by_id(segs[1])
            if project is None:
                return 404, {"code": "404", "reason": "NotFound"}
            if method == "GET":
                return 200, project
            payload = body or {}
            allowed = {"name", "description", "state"}
            if any(key not in allowed for key in payload):
                return 400, {"code": "400", "reason": "InvalidInput"}
            if any(value is None for value in payload.values()):
                return 400, {"code": "400", "reason": "InvalidInput"}
            if project["state"] == "closed":
                return 409, {
                    "code": "409",
                    "reason": "ProjectClosed",
                    "message": f"Project '{project['id']}' is closed and cannot be modified",
                    "status": "409",
                }
            if payload.get("state") == "closed":
                closure = next(
                    (
                        c
                        for c in self.checklists
                        if c["customerProjectId"] == project["id"]
                        and c["kind"] == "closure"
                    ),
                    None,
                )
                refusal = None
                if closure is None:
                    refusal = "NoClosureChecklist"
                else:
                    items = [
                        i
                        for i in self.checklist_items
                        if i["projectChecklistId"] == closure["id"]
                    ]
                    if any(i["mandatory"] and i["state"] == "open" for i in items):
                        refusal = "OpenMandatoryClosureItems"
                    elif self._acceptance_for(project["id"]) is None:
                        refusal = "MissingCustomerAcceptance"
                if refusal is not None:
                    return 409, {
                        "code": "409",
                        "reason": refusal,
                        "message": refusal,
                        "status": "409",
                    }
            if "name" in payload:
                project["name"] = str(payload["name"])
            if "description" in payload:
                project["description"] = str(payload["description"])
            if "state" in payload:
                project["state"] = str(payload["state"])
            project["lastUpdated"] = _now_iso()
            return 200, project
        if (
            len(segs) == 3
            and segs[0] == "customerProject"
            and segs[2] == "assign"
            and method == "POST"
        ):
            project = self._project_by_id(segs[1])
            if project is None:
                return 404, {"code": "404", "reason": "NotFound"}
            payload = body or {}
            has_owner = payload.get("targetOwner") is not None
            has_group = payload.get("targetGroupId") is not None
            if has_owner == has_group:
                return 400, {
                    "code": "400",
                    "reason": "InvalidInput",
                    "message": "Exactly one of targetOwner or targetGroupId is required",
                    "status": "400",
                }
            if project["state"] == "closed":
                return 409, {
                    "code": "409",
                    "reason": "ProjectClosed",
                    "message": f"Project '{project['id']}' is closed and cannot be modified",
                    "status": "409",
                }
            if has_group:
                group_id = str(payload["targetGroupId"])
                group = self._group_by_id(group_id)
                if group is None:
                    return 400, {
                        "code": "400",
                        "reason": "InvalidTarget",
                        "message": f"User group '{group_id}' does not exist",
                        "status": "400",
                    }
                project["ownerGroupId"] = group_id
                project["ownerGroupName"] = group["name"]
                project["ownerDisplayName"] = group["name"]
                project["ownerUserId"] = None
            else:
                target = str(payload["targetOwner"])
                user = self._user_by_id(target)
                if user is None or user["status"] != "active":
                    return 400, {
                        "code": "400",
                        "reason": "InvalidTarget",
                        "message": f"User '{target}' is not active",
                        "status": "400",
                    }
                if not self._user_holds_role(target, "customerProjectManager"):
                    return 400, {
                        "code": "400",
                        "reason": "InvalidTarget",
                        "message": (
                            f"User '{target}' does not hold the project-manager role"
                        ),
                        "status": "400",
                    }
                if not self._covers_customer(
                    target, str(project["customerExternalId"])
                ):
                    return 400, {
                        "code": "400",
                        "reason": "InvalidTarget",
                        "message": (
                            f"User '{target}' does not cover customer "
                            f"'{project['customerExternalId']}'"
                        ),
                        "status": "400",
                    }
                project["ownerUserId"] = target
                project["ownerDisplayName"] = self._display_name(user)
                project["ownerGroupId"] = None
                project["ownerGroupName"] = None
            project["lastUpdated"] = _now_iso()
            return 200, project

        # ---- projectTask ------------------------------------------------
        if segs == ["projectTask"]:
            if method == "GET":
                items = list(self.tasks)
                project_filter = _query_first(query, "customerProjectId")
                if project_filter is not None:
                    items = [
                        t for t in items if t.get("customerProjectId") == project_filter
                    ]
                return 200, items
            if method == "POST":
                payload = body or {}
                project_id = str(payload.get("customerProjectId", ""))
                title = str(payload.get("title", ""))
                project = self._project_by_id(project_id)
                if not title.strip():
                    return 400, {"code": "400", "reason": "InvalidInput"}
                if project is None:
                    return 404, {"code": "404", "reason": "NotFound"}
                if project["state"] == "closed":
                    return 409, {
                        "code": "409",
                        "reason": "ProjectClosed",
                        "message": f"Project '{project_id}' is closed and cannot be modified",
                        "status": "409",
                    }
                if payload.get("status", "open") != "open":
                    return 400, {"code": "400", "reason": "InvalidInput"}
                task_id = str(uuid.uuid4())
                task = {
                    "id": task_id,
                    "href": f"{PM_BASE_PATH}/projectTask/{task_id}",
                    "@type": "ProjectTask",
                    "customerProjectId": project_id,
                    "title": title,
                    "description": payload.get("description"),
                    "owner": payload.get("owner"),
                    "status": "open",
                    "dueDate": payload.get("dueDate"),
                    "createdDate": _now_iso(),
                    "lastUpdated": _now_iso(),
                }
                self.tasks.append(task)
                return 201, task

        # ---- overdueTask ------------------------------------------------
        if segs == ["overdueTask"] and method == "GET":
            now = _now_iso()
            overdue = []
            for task in self.tasks:
                due = task.get("dueDate")
                if task.get("status") != "open" or not due or str(due) >= now:
                    continue
                overdue.append(
                    {
                        "id": task["id"],
                        "href": f"{PM_BASE_PATH}/overdueTask/{task['id']}",
                        "@type": "OverdueTask",
                        "title": task["title"],
                        "status": task["status"],
                        "customerProjectId": task["customerProjectId"],
                        "dueDate": due,
                        "owner": task.get("owner"),
                        "daysPastDue": 1,
                    }
                )
            return 200, overdue

        # ---- projectChecklist -------------------------------------------
        if segs == ["projectChecklist"] and method == "GET":
            items = list(self.checklists)
            project_filter = _query_first(query, "customerProjectId")
            kind_filter = _query_first(query, "kind")
            if project_filter is not None:
                items = [c for c in items if c["customerProjectId"] == project_filter]
            if kind_filter is not None:
                items = [c for c in items if c["kind"] == kind_filter]
            return 200, items
        if segs == ["projectChecklistItem"] and method == "GET":
            checklist_filter = _query_first(query, "projectChecklistId")
            items = list(self.checklist_items)
            if checklist_filter is not None:
                items = [
                    i for i in items if i["projectChecklistId"] == checklist_filter
                ]
            return 200, items
        if (
            len(segs) == 3
            and segs[0] == "projectChecklistItem"
            and segs[2] == "complete"
            and method == "POST"
        ):
            item = next((i for i in self.checklist_items if i["id"] == segs[1]), None)
            if item is None:
                return 404, {"code": "404", "reason": "NotFound"}
            checklist = next(
                (c for c in self.checklists if c["id"] == item["projectChecklistId"]),
                None,
            )
            project = (
                self._project_by_id(checklist["customerProjectId"])
                if checklist is not None
                else None
            )
            if project is not None and project["state"] == "closed":
                return 409, {
                    "code": "409",
                    "reason": "ProjectClosed",
                    "message": (
                        f"Project '{project['id']}' is closed and cannot be modified"
                    ),
                    "status": "409",
                }
            if item["state"] == "complete":
                return 200, item
            item["state"] = "complete"
            item["completedByUserId"] = "sub-admin"
            item["completedAt"] = _now_iso()
            if item.get("itemKey") == CUSTOMER_ACCEPTANCE_KEY and project is not None:
                acceptance_id = str(uuid.uuid4())
                self.acceptances.append(
                    {
                        "id": acceptance_id,
                        "href": f"{PM_BASE_PATH}/projectAcceptance/{acceptance_id}",
                        "@type": "ProjectAcceptance",
                        "customerProjectId": project["id"],
                        "acceptedByUserId": "sub-admin",
                        "acceptedAt": item["completedAt"],
                        "evidenceReference": (body or {}).get("evidenceReference"),
                    }
                )
            return 200, item
        if segs == ["projectAcceptance"] and method == "GET":
            project_filter = _query_first(query, "customerProjectId")
            items = list(self.acceptances)
            if project_filter is not None:
                items = [a for a in items if a["customerProjectId"] == project_filter]
            return 200, items

        return 404, {"code": "404", "reason": "NotFound"}


class FakeDirectory:
    """In-process demo-user directory for --self-check: creates the missing
    demo users with deterministic subs (no Cognito, no Secrets Manager)."""

    def __init__(self, api: FakeApi) -> None:
        self.api = api
        # Users that pre-exist with deterministic subs (matching FakeApi's seed).
        self._sub_by_username = {
            "admin": "sub-admin",
            "pm-1": "sub-pm-1",
            "pm-2": "sub-pm-2",
            "pm-3": "sub-pm-3",
            "ops-1": "sub-ops-1",
            "pm-noemail": "sub-pm-noemail",
        }

    def provision(self, spec: dict[str, Any]) -> tuple[str, bool]:
        username = spec["username"]
        sub = self._sub_by_username.get(username, f"sub-{username}")
        self._sub_by_username[username] = sub
        created = not any(u["id"] == sub for u in self.api.users)
        if created:
            self.api.users.append(
                {"id": sub, "email": spec.get("email"), "status": "active"}
            )
        return sub, created


# ---------------------------------------------------------------------------
# Live HTTP + directory (delivered seeding mechanism; lazy AWS imports)
# ---------------------------------------------------------------------------


class LiveHttpApi:
    """HTTP transport for the seeded endpoints (PM + identity-access APIs)."""

    def __init__(self, *, pm_base: str, identity_base: str) -> None:
        self.pm_base = pm_base.rstrip("/")
        self.identity_base = identity_base.rstrip("/")
        self.timeout_s = 30

    def _base_for(self, path: str) -> str:
        identity_resources = (
            "/role",
            "/user",
            "/userGroup",
            "/userGroupMember",
            "/userRole",
            "/customerAssignment",
            "/programAssignment",
        )
        if any(path.startswith(resource) for resource in identity_resources):
            return self.identity_base
        return self.pm_base

    def request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]:
        url = self._base_for(path) + path
        headers: dict[str, str] = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            if method == "PATCH":
                headers.setdefault("Content-Type", "application/merge-patch+json")
            else:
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
            raise SeedError(f"could not reach {url}: {exc.reason}") from exc


class LiveDirectory:
    """Resolves the delivered seeded users and provisions missing demo users
    through the delivered identity seed mechanism (Cognito AdminCreateUser +
    permanent password in Secrets Manager + identity_user mirror row).

    Secrets are generated, stored in Secrets Manager, and never logged or
    returned."""

    def __init__(self, *, outputs: dict[str, Any], region: str) -> None:
        self.outputs = outputs
        self.region = region
        identity = outputs.get(IDENTITY_STACK) or {}
        foundation = outputs.get(FOUNDATION_STACK) or {}
        self.user_pool_id = str(identity.get("UserPoolId", ""))
        self.dsql_endpoint = str(foundation.get("DsqlClusterEndpoint", ""))
        if not self.user_pool_id:
            raise ConfigError(
                f"{IDENTITY_STACK} outputs missing UserPoolId — deploy the Identity stack first"
            )
        if not self.dsql_endpoint:
            raise ConfigError(
                f"{FOUNDATION_STACK} outputs missing DsqlClusterEndpoint — deploy Foundation first"
            )

    def provision(self, spec: dict[str, Any]) -> tuple[str, bool]:
        import boto3  # type: ignore[import-untyped]  # lazy — self-check never needs boto3

        cognito = boto3.client("cognito-idp", region_name=self.region)
        secretsmanager = boto3.client("secretsmanager", region_name=self.region)
        username = spec["cognito_username"]
        secret_name = spec["password_secret"]
        mirror_email = spec.get("email")
        cognito_email = spec.get("cognito_email") or mirror_email
        try:
            existing = cognito.admin_get_user(
                UserPoolId=self.user_pool_id, Username=username
            )
        except Exception:  # noqa: BLE001 - absent user raises UserNotFound
            existing = None
        created_user = existing is None
        if existing is not None:
            sub = self._extract_sub(existing)
        else:
            password = self._generate_password()
            attributes: list[dict[str, str]] = []
            if cognito_email:
                attributes = [
                    {"Name": "email", "Value": str(cognito_email)},
                    {"Name": "email_verified", "Value": "true"},
                ]
            response = cognito.admin_create_user(
                UserPoolId=self.user_pool_id,
                Username=username,
                TemporaryPassword=password,
                MessageAction="SUPPRESS",
                UserAttributes=attributes,
            )
            sub = self._extract_sub(response)
            try:
                secretsmanager.create_secret(
                    Name=secret_name,
                    SecretString=password,
                    Description=f"Galaxy seeded user password ({secret_name})",
                )
            except Exception:  # noqa: BLE001 - secret may already exist
                secretsmanager.put_secret_value(
                    SecretId=secret_name, SecretString=password
                )
            cognito.admin_set_user_password(
                UserPoolId=self.user_pool_id,
                Username=username,
                Password=password,
                Permanent=True,
            )
        # The user's role group is granted via POST /userRole (which also
        # adds the Cognito group membership) — nothing to do here.
        self._mirror_user(sub=sub, email=mirror_email)
        return sub, created_user

    @staticmethod
    def _extract_sub(response: dict[str, Any]) -> str:
        attributes = response.get("UserAttributes") or response.get("User", {}).get(
            "Attributes", []
        )
        for attribute in attributes:
            if attribute.get("Name") == "sub":
                return str(attribute.get("Value"))
        raise SeedError("Cognito response carried no sub")

    @staticmethod
    def _generate_password() -> str:
        import secrets as pysecrets
        import string

        upper, lower = string.ascii_uppercase, string.ascii_lowercase
        digits, symbols = string.digits, "!@#$%^&*()-_=+"
        alphabet = upper + lower + digits + symbols
        rng = pysecrets.SystemRandom()
        chars = [
            pysecrets.choice(upper),
            pysecrets.choice(lower),
            pysecrets.choice(digits),
            pysecrets.choice(symbols),
        ]
        chars += [pysecrets.choice(alphabet) for _ in range(20)]
        rng.shuffle(chars)
        return "".join(chars)

    def _mirror_user(self, *, sub: str, email: str | None) -> None:
        """Mirror the user into identity_user (parameterized SQL only; the
        delivered seed store's get-or-create pattern). A row that already
        carries the desired email and active status is left untouched so a
        re-run changes nothing."""
        from aurora_dsql_psycopg import connect  # type: ignore[import-untyped]

        conn = connect(host=self.dsql_endpoint, region=self.region, user="admin")
        conn.autocommit = True
        try:
            with conn.transaction(), conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, email, status FROM identity_user WHERE user_id = %s",
                    (sub,),
                )
                row = cursor.fetchone()
            if row is not None and row[1] == email and str(row[2]) == "active":
                return
            with conn.transaction(), conn.cursor() as cursor:
                if row is None:
                    cursor.execute(
                        "INSERT INTO identity_user (user_id, email, status) "
                        "VALUES (%s, %s, 'active')",
                        (sub, email),
                    )
                else:
                    cursor.execute(
                        "UPDATE identity_user SET email = %s, status = 'active', "
                        "updated_at = now() WHERE user_id = %s",
                        (email, sub),
                    )
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Self-check
# ---------------------------------------------------------------------------


def self_check() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(
            f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")
        )
        if not ok:
            failures.append(name)

    api = FakeApi()
    directory = FakeDirectory(api)
    admin_token = "admin-token"

    try:
        first = run_seed(api, directory, admin_token=admin_token)
        writes_before_second = api.writes_issued
        second = run_seed(api, directory, admin_token=admin_token)
    except SeedError as exc:
        check("seed runs without error", False, str(exc))
        return 1

    # --- closure template invariant payload ------------------------------
    payload_ok = has_mandatory_customer_acceptance(CLOSURE_TEMPLATE_PAYLOAD)
    check(
        "closure template payload carries a mandatory customerAcceptance item",
        payload_ok and CLOSURE_TEMPLATE_PAYLOAD["kind"] == "closure",
        "itemKey=customerAcceptance, mandatory=true",
    )
    closure_created = [
        tpl for tpl in api.created_templates if tpl.get("kind") == "closure"
    ]
    check(
        "closure template created via API with the mandatory item",
        len(closure_created) == 1
        and has_mandatory_customer_acceptance(closure_created[0]),
    )

    # --- templates -------------------------------------------------------
    handoff_created = [
        tpl for tpl in api.created_templates if tpl.get("kind") == "handoff"
    ]
    handoff_mix = (
        bool(handoff_created)
        and any(item.get("mandatory") is True for item in handoff_created[0]["items"])
        and any(item.get("mandatory") is False for item in handoff_created[0]["items"])
    )
    check(
        "handoff template has a mandatory mix, priority 1, active",
        handoff_mix
        and handoff_created[0]["priority"] == 1
        and handoff_created[0]["active"] is True,
    )
    closure_tpl = next(
        (tpl for tpl in api.templates if tpl.get("kind") == "closure"), None
    )
    check(
        "closure template stored priority 1 active",
        closure_tpl is not None
        and closure_tpl.get("priority") == 1
        and closure_tpl.get("active") is True
        and has_mandatory_customer_acceptance(closure_tpl),
    )

    # --- idempotency: a second run issues no creates ----------------------
    check(
        "first run issued creates",
        first["creates"] > 0,
        f"creates={first['creates']}",
    )
    check(
        "second run issues no creates (idempotent)",
        second["creates"] == 0,
        f"creates={second['creates']}",
    )
    check(
        "second run state unchanged (templates, rules, groups, projects, tasks)",
        len(api.templates) == 2
        and len(api.rules) == 3
        and len(api.groups) == 2
        and len(api.projects) == 4
        and len(api.tasks) == 1,
        f"templates={len(api.templates)} rules={len(api.rules)} "
        f"groups={len(api.groups)} projects={len(api.projects)} "
        f"tasks={len(api.tasks)}",
    )
    check(
        "second run issues no writes (idempotent)",
        api.writes_issued == writes_before_second,
        f"new_writes={api.writes_issued - writes_before_second}",
    )

    # --- demo users in every role ----------------------------------------
    subs = first["subs"]
    expected_users = {
        "admin": "admin",
        "pm-1": "customerProjectManager",
        "pm-2": "customerProjectManager",
        "pm-3": "customerProjectManager",
        "pgm-1": "programManager",
        "internal-ro-1": "internalReadOnly",
        "ops-1": "orderOperations",
        "pm-noemail": "customerProjectManager",
        "u-9": "customerProjectManager",
    }
    for username, role in expected_users.items():
        sub = subs.get(username, "")
        check(
            f"demo user {username} exists holding {role}",
            bool(sub)
            and any(u["id"] == sub for u in api.users)
            and api._user_holds_role(sub, role),
        )
    check(
        "fail-safe deactivated targets are disabled (pm-deactivated and u-9)",
        any(
            u["id"] == subs.get("pm-deactivated") and u["status"] == "disabled"
            for u in api.users
        )
        and any(
            u["id"] == subs.get("u-9") and u["status"] == "disabled" for u in api.users
        )
        and first["deactivated"] == 2
        and second["deactivated"] == 0,
    )

    # --- assignment rules ------------------------------------------------
    rules = api.rules
    pm1_sub = subs["pm-1"]
    pm2_sub = subs["pm-2"]
    deactivated_sub = subs["pm-deactivated"]
    check(
        "rule matching demo customer customer-b -> pm-2",
        any(
            r["priority"] == 10
            and r["customerExternalId"] == "customer-b"
            and r["targetUserId"] == pm2_sub
            for r in rules
        ),
    )
    check(
        "rule points at the DEACTIVATED target (fail-safe)",
        any(
            r["priority"] == 20 and r["targetUserId"] == deactivated_sub for r in rules
        ),
    )
    check(
        "rule target does not cover the customer (fail-safe)",
        any(
            r["priority"] == 30
            and r["customerExternalId"] == "customer-fail-safe-uncovered"
            and r["targetUserId"] == pm1_sub
            for r in rules
        )
        and not any(
            ca["user"]["id"] == pm1_sub
            and ca["customer"]["id"] == "customer-fail-safe-uncovered"
            for ca in api.customer_assignments
        ),
    )

    # --- supervision -----------------------------------------------------
    pgm_sub = subs["pgm-1"]
    pairs = {
        (pa["programManager"]["id"], pa["projectManager"]["id"])
        for pa in api.program_assignments
    }
    check(
        "demo supervision pgm-1 -> pm-1, pm-2",
        pairs == {(pgm_sub, pm1_sub), (pgm_sub, pm2_sub)},
    )
    check(
        "demo customer assignments pm-1->customer-a, pm-2->customer-a,customer-b",
        {(ca["user"]["id"], ca["customer"]["id"]) for ca in api.customer_assignments}
        == {
            (pm1_sub, "customer-a"),
            (pm2_sub, "customer-a"),
            (pm2_sub, "customer-b"),
        },
    )

    # --- group scenario (assign-projects-through-user-groups) ------------
    pm3_sub = subs.get("pm-3", "")
    pm_noemail_sub = subs.get("pm-noemail", "")
    ops1_sub = subs.get("ops-1", "")
    u9_sub = subs.get("u-9", "")

    groups_by_name = {str(g.get("name")): g for g in api.groups}
    g1 = groups_by_name.get("Connectivity PMs")
    g2 = groups_by_name.get("Field Services")
    check("user group Connectivity PMs exists", g1 is not None)
    check("user group Field Services exists", g2 is not None)
    g1_id = str(g1["id"]) if g1 is not None else ""
    if g1 is not None:
        g1_admins = {str(a.get("id")) for a in g1.get("administrators", [])}
        g1_members = {
            str(m["user"]["id"]): m
            for m in g1.get("members", [])
            if isinstance(m, dict) and isinstance(m.get("user"), dict)
        }
        g1_customers = {str(c.get("id")) for c in g1.get("coveredCustomers", [])}
        check("Connectivity PMs admin is pm-1", g1_admins == {pm1_sub})
        check(
            "Connectivity PMs members are pm-2 and pm-noemail",
            set(g1_members) == {pm2_sub, pm_noemail_sub},
            f"members={len(g1_members)}",
        )
        check(
            "Connectivity PMs shows pm-2 by email",
            g1_members.get(pm2_sub, {}).get("displayName") == "pm-2@example.internal",
        )
        check(
            "Connectivity PMs shows pm-noemail by identifier",
            g1_members.get(pm_noemail_sub, {}).get("displayName") == pm_noemail_sub,
        )
        check(
            "Connectivity PMs covers customer-b",
            g1_customers == {"customer-b"},
            f"covered={len(g1_customers)}",
        )
    if g2 is not None:
        g2_admins = {str(a.get("id")) for a in g2.get("administrators", [])}
        g2_members = {
            str(m["user"]["id"])
            for m in g2.get("members", [])
            if isinstance(m, dict) and isinstance(m.get("user"), dict)
        }
        g2_customers = {str(c.get("id")) for c in g2.get("coveredCustomers", [])}
        check("Field Services admin is pm-3", g2_admins == {pm3_sub})
        check("Field Services member is pm-2", g2_members == {pm2_sub})
        check(
            "Field Services covers customer-a",
            g2_customers == {"customer-a"},
            f"covered={len(g2_customers)}",
        )
    check(
        "group scenario rows created once (2 groups, 3 memberships)",
        first["creates_by_kind"].get("groups", 0) == 2
        and first["creates_by_kind"].get("group_members", 0) == 3
        and second["creates_by_kind"].get("groups", 0) == 0
        and second["creates_by_kind"].get("group_members", 0) == 0,
    )

    projects_by_name = {str(p.get("name")): p for p in api.projects}
    p1 = projects_by_name.get(UNASSIGNED_PROJECT_NAME)
    p2 = projects_by_name.get(GROUP_QUEUE_PROJECT_NAME)
    p3 = projects_by_name.get(OWNED_PROJECT_NAME)
    p4 = projects_by_name.get(CLOSED_PROJECT_NAME)
    check(
        "unassigned project exists with no owner and no group",
        p1 is not None
        and p1.get("state") == "active"
        and p1.get("ownerUserId") is None
        and p1.get("ownerGroupId") is None,
    )
    check(
        "group-queue project waits in Connectivity PMs queue",
        p2 is not None
        and p2.get("state") == "active"
        and p2.get("ownerGroupId") == g1_id
        and p2.get("ownerGroupName") == "Connectivity PMs"
        and p2.get("ownerDisplayName") == "Connectivity PMs"
        and p2.get("ownerUserId") is None,
    )
    check(
        "owned project is owned by pm-1",
        p3 is not None
        and p3.get("ownerUserId") == pm1_sub
        and p3.get("ownerGroupId") is None
        and p3.get("ownerDisplayName") == "pm-1@example.internal",
    )
    check(
        "closed project exists in state closed",
        p4 is not None and p4.get("state") == "closed",
    )
    if p4 is not None:
        closure = next(
            (
                c
                for c in api.checklists
                if c["customerProjectId"] == p4["id"] and c.get("kind") == "closure"
            ),
            None,
        )
        closure_items = [
            i
            for i in api.checklist_items
            if closure is not None and i["projectChecklistId"] == closure["id"]
        ]
        acceptance = next(
            (a for a in api.acceptances if a["customerProjectId"] == p4["id"]),
            None,
        )
        check(
            "closed project mandatory closure items are complete",
            closure is not None
            and bool(closure_items)
            and all(i["state"] == "complete" for i in closure_items if i["mandatory"]),
        )
        check(
            "closed project has a captured customer acceptance",
            acceptance is not None
            and acceptance.get("evidenceReference") == CLOSURE_EVIDENCE_REFERENCE,
        )
    overdue_task = next(
        (
            t
            for t in api.tasks
            if t.get("title") == OVERDUE_TASK_TITLE
            and p3 is not None
            and t.get("customerProjectId") == p3.get("id")
        ),
        None,
    )
    check(
        "overdue task seeded on pm-1's project",
        overdue_task is not None
        and overdue_task.get("owner") == pm1_sub
        and overdue_task.get("status") == "open"
        and overdue_task.get("dueDate") == OVERDUE_TASK_DUE_DATE,
    )
    overdue_status, overdue_items = api.request(
        "GET", "/overdueTask", token=admin_token
    )
    check(
        "overdue task is listed by /overdueTask",
        overdue_status == 200
        and isinstance(overdue_items, list)
        and any(
            isinstance(item, dict) and item.get("title") == OVERDUE_TASK_TITLE
            for item in overdue_items
        ),
    )
    pm_noemail_user = next(
        (
            api._public_user(u)
            for u in api.users
            if u["id"] == pm_noemail_sub and pm_noemail_sub
        ),
        None,
    )
    check(
        "pm-noemail exists with no email and displays by identifier",
        pm_noemail_user is not None
        and pm_noemail_user.get("email") is None
        and pm_noemail_user.get("displayName") == pm_noemail_sub,
    )
    ops_user = next((u for u in api.users if u["id"] == ops1_sub and ops1_sub), None)
    check(
        "ops-1 holds only the orderOperations role",
        ops_user is not None
        and ops_user.get("status") == "active"
        and api._role_names(ops1_sub) == {"orderOperations"},
    )
    check(
        "u-9 is deactivated",
        any(u["id"] == u9_sub and u["status"] == "disabled" for u in api.users)
        and first["deactivated"] == 2
        and second["deactivated"] == 0,
    )

    if failures:
        print(f"seed self-check FAILED ({len(failures)} failures)")
        return 1
    print("seed self-check PASS")
    return 0


# ---------------------------------------------------------------------------
# Live run + CLI
# ---------------------------------------------------------------------------


def _load_outputs() -> dict[str, Any]:
    if not OUTPUTS_FILE.exists():
        raise ConfigError(
            f"outputs file not found: {OUTPUTS_FILE}. Pass --api-url and "
            "--identity-api-url, or deploy the dev stacks first."
        )
    try:
        data = json.loads(OUTPUTS_FILE.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"outputs file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("outputs file is not a JSON object")
    return data


def _resolve_base_urls(args: Any, outputs: dict[str, Any]) -> tuple[str, str]:
    pm = outputs.get(PM_STACK) or {}
    identity_access = outputs.get(IDENTITY_ACCESS_STACK) or {}
    pm_base = args.api_url or (
        str(pm["ApiEndpoint"]).rstrip("/") + PM_BASE_PATH
        if pm.get("ApiEndpoint")
        else None
    )
    identity_base = args.identity_api_url or (
        str(identity_access["IdentityAccessApiUrl"]).rstrip("/") + IDENTITY_BASE_PATH
        if identity_access.get("IdentityAccessApiUrl")
        else None
    )
    if not pm_base:
        raise ConfigError(
            f"--api-url is required ({PM_STACK}.ApiEndpoint not found in outputs)"
        )
    if not identity_base:
        raise ConfigError(
            "--identity-api-url is required "
            f"({IDENTITY_ACCESS_STACK}.IdentityAccessApiUrl not found in outputs)"
        )
    return pm_base, identity_base


def _sign_in_admin(outputs: dict[str, Any], region: str) -> str:
    """Programmatic sign-in as galaxy-admin (password read from Secrets
    Manager at run time — never hard-coded, never printed)."""
    import boto3  # lazy — self-check never needs boto3

    identity = outputs.get(IDENTITY_STACK) or {}
    client_id = str(identity.get("UserPoolClientId", ""))
    if not client_id:
        raise ConfigError(f"{IDENTITY_STACK} outputs missing UserPoolClientId")
    secretsmanager = boto3.client("secretsmanager", region_name=region)
    password = str(
        secretsmanager.get_secret_value(SecretId=ADMIN_PASSWORD_SECRET)["SecretString"]
    )
    cognito = boto3.client("cognito-idp", region_name=region)
    try:
        response = cognito.initiate_auth(
            ClientId=client_id,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": "galaxy-admin", "PASSWORD": password},
        )
    except Exception as exc:
        raise ConfigError(
            "admin sign-in failed — pass --admin-token or check the seeded "
            "galaxy-admin credentials"
        ) from exc
    result = response.get("AuthenticationResult") or {}
    token = result.get("AccessToken")
    if not token:
        raise ConfigError("admin sign-in returned no AccessToken")
    return str(token)


def run_live(args: Any) -> int:
    outputs = _load_outputs()
    pm_base, identity_base = _resolve_base_urls(args, outputs)
    admin_token = args.admin_token or _sign_in_admin(outputs, REGION)
    api = LiveHttpApi(pm_base=pm_base, identity_base=identity_base)
    directory = LiveDirectory(outputs=outputs, region=REGION)
    summary = run_seed(api, directory, admin_token=admin_token)
    print(
        "seed complete: "
        f"creates={summary['creates']} by_kind={summary['creates_by_kind']} "
        f"deactivated={summary['deactivated']}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Seed demo/test data for add-pm-assignment-and-checklists"
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="run in-process (fake API, no network) proving idempotency and the closure-template invariant",
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="project-management API base URL (default: outputs ApiEndpoint + base path)",
    )
    parser.add_argument(
        "--identity-api-url",
        default=None,
        help="identity-access API base URL (default: IdentityAccessApiUrl + base path)",
    )
    parser.add_argument(
        "--admin-token",
        default=None,
        help="admin Cognito access token (default: programmatic sign-in as galaxy-admin)",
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
    except SeedError as exc:
        print(f"seed failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
