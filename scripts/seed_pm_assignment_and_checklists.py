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
  ``pm-2`` -> ``customer-a`` and ``customer-b``.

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
DEMO_USERS: tuple[dict[str, str], ...] = (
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
        "username": "pm-deactivated",
        "cognito_username": "pm-deactivated",
        "email": "pm-deactivated@example.internal",
        "role": "customerProjectManager",
        "password_secret": FIXTURE_PASSWORD_SECRET.format(username="pm-deactivated"),
    },
)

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

#: The deactivated fail-safe target user (deactivated via the identity API).
DEACTIVATED_USERNAME = "pm-deactivated"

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

    def provision(self, spec: dict[str, str]) -> str: ...


def _new_idempotency_key(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4()}"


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
    #    provision the missing ones through the delivered seed mechanism).
    users = _list(api, "/user?limit=200", admin_token)
    subs: dict[str, str] = {}
    for spec in DEMO_USERS:
        email = spec["email"].lower()
        match = next(
            (user for user in users if str(user.get("email") or "").lower() == email),
            None,
        )
        if match is not None:
            subs[spec["username"]] = str(match["id"])
        else:
            sub = directory.provision(spec)
            users.append({"id": sub, "email": spec["email"], "status": "active"})
            subs[spec["username"]] = sub
            creates["users"] += 1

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

    # 5. Deactivate the fail-safe target user (idempotent; GET shows status).
    deactivated_sub = subs[DEACTIVATED_USERNAME]
    status, body = api.request(
        "GET",
        f"/user/{urllib.parse.quote(deactivated_sub, safe='')}",
        token=admin_token,
    )
    _expect(status, body, (200,), "read deactivated target user")
    current_status = body.get("status") if isinstance(body, dict) else None
    if current_status != "disabled":
        status, body = api.request(
            "POST",
            f"/user/{urllib.parse.quote(deactivated_sub, safe='')}/deactivate",
            token=admin_token,
            idempotency_key=_new_idempotency_key(
                f"seed-deactivate-{DEACTIVATED_USERNAME}"
            ),
        )
        _expect(status, body, (200, 409), "deactivate fail-safe target")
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
        self.users: list[dict[str, Any]] = [
            {
                "id": "sub-admin",
                "email": "admin@galaxy-dev.example",
                "status": "active",
            },
            {"id": "sub-pm-1", "email": "pm-1@example.internal", "status": "active"},
            {"id": "sub-pm-2", "email": "pm-2@example.internal", "status": "active"},
        ]
        self.user_roles: list[dict[str, Any]] = []
        self.customer_assignments: list[dict[str, Any]] = []
        self.program_assignments: list[dict[str, Any]] = []
        self.templates: list[dict[str, Any]] = []
        self.rules: list[dict[str, Any]] = []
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
            return 200, list(self.users)
        if len(segs) == 2 and segs[0] == "user" and method == "GET":
            match = next((u for u in self.users if u["id"] == segs[1]), None)
            return (
                (200, match) if match else (404, {"code": "404", "reason": "NotFound"})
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
                    "active": payload.get("active", True),
                }
                self.rules.append(rule)
                self.created_rules.append(dict(payload))
                return 201, rule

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
        }

    def provision(self, spec: dict[str, str]) -> str:
        username = spec["username"]
        sub = self._sub_by_username.get(username, f"sub-{username}")
        self._sub_by_username[username] = sub
        if not any(u["id"] == sub for u in self.api.users):
            self.api.users.append(
                {"id": sub, "email": spec["email"], "status": "active"}
            )
        return sub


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

    def provision(self, spec: dict[str, str]) -> str:
        import boto3  # type: ignore[import-untyped]  # lazy — self-check never needs boto3

        cognito = boto3.client("cognito-idp", region_name=self.region)
        secretsmanager = boto3.client("secretsmanager", region_name=self.region)
        username = spec["cognito_username"]
        secret_name = spec["password_secret"]
        try:
            existing = cognito.admin_get_user(
                UserPoolId=self.user_pool_id, Username=username
            )
        except Exception:  # noqa: BLE001 - absent user raises UserNotFound
            existing = None
        if existing is not None:
            sub = self._extract_sub(existing)
        else:
            password = self._generate_password()
            created = cognito.admin_create_user(
                UserPoolId=self.user_pool_id,
                Username=username,
                TemporaryPassword=password,
                MessageAction="SUPPRESS",
                UserAttributes=[
                    {"Name": "email", "Value": spec["email"]},
                    {"Name": "email_verified", "Value": "true"},
                ],
            )
            sub = self._extract_sub(created)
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
        self._mirror_user(sub=sub, email=spec["email"])
        return sub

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

    def _mirror_user(self, *, sub: str, email: str) -> None:
        """Mirror the user into identity_user (parameterized SQL only; the
        delivered seed store's get-or-create pattern)."""
        from aurora_dsql_psycopg import connect  # type: ignore[import-untyped]

        conn = connect(host=self.dsql_endpoint, region=self.region, user="admin")
        conn.autocommit = True
        try:
            with conn.transaction(), conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM identity_user WHERE user_id = %s", (sub,)
                )
                row = cursor.fetchone()
            with conn.transaction(), conn.cursor() as cursor:
                if row is None:
                    cursor.execute(
                        "INSERT INTO identity_user (user_id, email, status) "
                        "VALUES (%s, %s, %s)",
                        (sub, email, "active"),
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
        "second run state unchanged (same template/rule counts)",
        len(api.templates) == 2 and len(api.rules) == 3,
        f"templates={len(api.templates)} rules={len(api.rules)}",
    )

    # --- demo users in every role ----------------------------------------
    subs = first["subs"]
    expected_users = {
        "admin": "admin",
        "pm-1": "customerProjectManager",
        "pm-2": "customerProjectManager",
        "pgm-1": "programManager",
        "internal-ro-1": "internalReadOnly",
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
        "fail-safe deactivated target is disabled",
        any(
            u["id"] == subs.get("pm-deactivated") and u["status"] == "disabled"
            for u in api.users
        )
        and first["deactivated"] == 1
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
