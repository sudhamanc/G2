"""WSGI adapter that serves the identity-access Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``identity_access.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/identity-access.yaml`` without AWS or a
running server (the ``health_wsgi.py`` pattern).

The harness always runs a *healthy admin* configuration:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/wrong-
  audience tokens are unreachable here by design (the token content is not
  verified) — they are covered by the unit suites (see README.md);
- the policy client is a fake that always returns ``ALLOW`` (the deny/503
  paths are covered by ``packages/py-common/tests/test_policy.py`` and the
  handler unit tests);
- DSQL is an in-memory fake seeded with the demo inventory (two roles, two
  customers, records, users, one assignment, audit entries), with the
  migrations' ``DEFAULT now()`` columns applied on insert (the fake has no
  SQL defaults, so the harness adds them);
- the idempotency table is a moto-backed DynamoDB created by the contract
  test module's session fixture.
"""

from __future__ import annotations

import base64
import contextlib
import http
import io
import json
import os
import sys
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

ROOT = Path(__file__).resolve().parents[2]

# Make the service source and its test-only fakes importable without `uv sync`
# in the service (same convention as conftest.py for galaxy_health).
sys.path.insert(0, str(ROOT / "services" / "identity-access" / "src"))
sys.path.insert(0, str(ROOT / "services" / "identity-access" / "tests"))

# Environment the handlers read at import — set BEFORE importing identity_access.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-identity-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric("HandlerInvocation", ...) 500s mid-suite. NOTE: the deployed
# Lambdas must set POWERTOOLS_METRICS_NAMESPACE too (CDK gap, flagged to
# devops) — see factory/test-report.md.
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-identity-contract")
# The group-deletion guard's SSM parameter name (assign-projects-through-user-
# groups, task 3.3 / design › Configuration). The harness configures the
# healthy default: the parameter name and a working project-management double
# answering 200 with ``X-Total-Count: 0``, so the delivered 204 delete
# assertions stay exact (task 8.1).
os.environ.setdefault(
    "GALAXY_PM_API_ENDPOINT_PARAMETER",
    "/galaxy/dev/project-management/api-endpoint",
)
# The fail-closed toggle must never be set in a healthy configuration (TM-20).
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from identity_access import deps, router
from identity_access import project_management_client as pmc
from identity_access_fakedb import FakeDSQL, FakeDSQLProvider

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The verified admin caller every contract request runs as (JWT is injected,
#: not verified — see module docstring).
ADMIN_CALLER = Caller(
    kind="user",
    subject="admin-contract-sub",
    roles=("admin",),
    email="admin@example.com",
)

# Fixed seed ids (stable across runs; the contract never asserts specific ids).
ROLE_ADMIN_ID = uuid.UUID("2f1a7c1e-0000-4000-8000-000000000001")
ROLE_PM_ID = uuid.UUID("2f1a7c1e-0000-4000-8000-000000000002")
CUSTOMER_A_ID = uuid.UUID("3a2b1c0d-0000-4000-8000-000000000001")
CUSTOMER_B_ID = uuid.UUID("3a2b1c0d-0000-4000-8000-000000000002")
RECORD_A_ID = uuid.UUID("e6f2a3b4-0000-4000-8000-000000000001")
RECORD_B_ID = uuid.UUID("e6f2a3b4-0000-4000-8000-000000000002")
USER_ROLE_ID = uuid.UUID("7b3f9d2a-0000-4000-8000-000000000001")
ASSIGNMENT_ID = uuid.UUID("9c4e8a1b-0000-4000-8000-000000000001")
AUDIT_ID = uuid.UUID("d5a1b2c3-0000-4000-8000-000000000001")
SEED_TS = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)

#: The group-deletion guard fixtures (assign-projects-through-user-groups,
#: task 8.1 / design › D9, Deletion-guard flow, ADV-3). The healthy default is
#: the parameter name plus a validated API Gateway base URL and a working
#: project-management double answering 200 with ``X-Total-Count: 0``.
PM_GUARD_PARAMETER_ENV = "GALAXY_PM_API_ENDPOINT_PARAMETER"
PM_GUARD_PARAMETER_NAME = "/galaxy/dev/project-management/api-endpoint"
PM_GUARD_API_ID = "a1b2c3d4e5"
PM_GUARD_VALID_BASE = (
    f"https://{PM_GUARD_API_ID}.execute-api.us-east-2.amazonaws.com"
)
PM_GUARD_COLLECTION_PATH = "/tmf-api/projectManagement/v5/customerProject"
PM_GUARD_UNREACHABLE_MESSAGE = (
    "The project-management service is unreachable; the user group was not deleted"
)
PM_GUARD_POLICY_CONFIGURATION_MESSAGE = "The policy configuration is unavailable"

#: The malformed SSM value shapes the guard must refuse before sending any
#: token (ADV-3): ``http://``, another host, a port, userinfo, a path, a query,
#: a fragment and a non-URL string.
PM_GUARD_MALFORMED_VALUES = (
    "http://a1b2c3d4e5.execute-api.us-east-2.amazonaws.com",
    "https://evil.example",
    "https://a1b2c3d4e5.execute-api.us-east-2.amazonaws.com:8443",
    "https://admin:pw@a1b2c3d4e5.execute-api.us-east-2.amazonaws.com",
    "https://a1b2c3d4e5.execute-api.us-east-2.amazonaws.com/other",
    "https://a1b2c3d4e5.execute-api.us-east-2.amazonaws.com?x=1",
    "https://a1b2c3d4e5.execute-api.us-east-2.amazonaws.com#frag",
    "not-a-url",
    "",
)


class _PmGuardDouble:
    """The deletion guard's SSM resolver and project-management HTTP double.

    One object serves both injectable seams of ``identity_access.
    project_management_client``: the ``GetParameter`` reader (``get_parameter``)
    and the ``HttpTransport`` (``get``). It records every parameter read and
    every outbound request (including the forwarded ``Authorization`` header)
    so tests can assert that a malformed SSM value or a refused caller made
    **no** request and sent **no** token.

    Default: the validated base URL and a 200 empty collection with
    ``X-Total-Count: 0`` (the healthy configuration the delivered 204 delete
    tests rely on).
    """

    def __init__(self) -> None:
        self.parameter_value: Any = PM_GUARD_VALID_BASE
        self.parameter_error: BaseException | None = None
        self.parameter_calls: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.headers: dict[str, str] = {"X-Total-Count": "0"}
        self.body: bytes = b"[]"
        self.raises: BaseException | None = None

    # -- the SSM GetParameter seam ------------------------------------------
    def get_parameter(self, name: str) -> str:
        self.parameter_calls.append(name)
        if self.parameter_error is not None:
            raise self.parameter_error
        if self.parameter_value is None:
            raise ValueError("parameter not found")
        if not isinstance(self.parameter_value, str):
            raise TypeError("parameter value missing")
        return self.parameter_value

    # -- the HTTP transport seam --------------------------------------------
    def get(self, *, url: str, headers: dict[str, str]) -> Any:
        self.requests.append({"url": url, "headers": dict(headers)})
        if self.raises is not None:
            raise self.raises
        return pmc.HttpResponse(
            status=self.status, headers=dict(self.headers), body=self.body
        )

    # -- scripting helpers ---------------------------------------------------
    def script_empty(self) -> None:
        self.status = 200
        self.headers = {"X-Total-Count": "0"}
        self.body = b"[]"
        self.raises = None

    def script_projects(
        self,
        projects: Iterable[Any],
        *,
        total: int | None = None,
    ) -> None:
        """A 200 non-empty collection; ``total`` (``X-Total-Count``) defaults
        to the number of listed projects or may be larger (the bounded
        ``N = total - listed`` case)."""
        items: list[dict[str, Any]] = []
        for project in projects:
            if isinstance(project, dict):
                items.append(project)
            else:
                project_id, name = project
                items.append({"id": project_id, "name": name})
        count = len(items) if total is None else total
        self.status = 200
        self.headers = {"X-Total-Count": str(count)}
        self.body = json.dumps(items).encode("utf-8")
        self.raises = None

    def script_status(self, status: int) -> None:
        self.status = status
        self.headers = {}
        self.body = b""
        self.raises = None

    def script_body(
        self,
        body: bytes | str,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = dict(headers or {})
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.raises = None

    def script_raises(self, exc: BaseException) -> None:
        self.raises = exc

    def script_timeout(self) -> None:
        self.raises = TimeoutError("project-management read timed out")

    def script_redirect(self, location: str = "https://evil.example/next") -> None:
        self.status = 302
        self.headers = {"Location": location}
        self.body = b""
        self.raises = None

    def script_malformed_body(self) -> None:
        self.status = 200
        self.headers = {"X-Total-Count": "1"}
        self.body = b"{not-json"
        self.raises = None



#: The five additive Cedar actions of add-user-groups (task 5.1 / design ›
#: Security and IAM). The store-independent stand-in below evaluates their
#: permits exactly as the deployed statements read: principal is User only,
#: admin via adminFullAccess, group admin only when the administered set
#: contains the target group (item/membership) or is non-empty (collection /
#: directory search), and any User for the authority probe.
_GROUP_ACTIONS = frozenset(
    {
        "manageUserGroup",
        "manageGroupMembership",
        "readUserGroup",
        "searchDirectoryUsers",
        "readUserGroupAuthority",
    }
)


def _roles_of(record: dict[str, Any]) -> list[str]:
    """The principal's roles as the inline Cedar entity carries them."""
    entities = record.get("entities") or []
    principal = record.get("principal") or {}
    for entity in entities:
        identifier = entity.get("identifier") or {}
        if (
            identifier.get("entityType") == "User"
            and identifier.get("entityId") == principal.get("entityId")
        ):
            roles = (entity.get("attributes") or {}).get("roles") or {}
            return [
                str(item.get("string"))
                for item in roles.get("set") or []
                if isinstance(item, dict) and "string" in item
            ]
    return []


def _cedar_set(record: dict[str, Any], key: str) -> list[str]:
    value = (record.get("context") or {}).get(key) or {}
    return [
        str(item.get("string"))
        for item in value.get("set") or []
        if isinstance(item, dict) and "string" in item
    ]


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(decision="EXPLICIT_DENY")`` scripts a 403; ``set_policy(
    raises=...)`` scripts an unavailable policy service (503 fail closed). The
    default is an explicit ALLOW for the delivered actions.

    For the five additive add-user-groups actions the default ALLOW is
    replaced by a **store-independent stand-in for the deployed Cedar permits**
    (task 8.1): admin allow (``adminFullAccess``), group admin allow only when
    ``context.administeredGroups`` contains ``context.targetGroup`` (item /
    membership) or is non-empty (collection / user search), caller with
    neither authority deny, and any Client deny (``principal is User``). The
    stand-in also accepts ``set_policy(decision="ALLOW")`` to force an allow
    and never evaluates any delivered permit: those stay ALLOW as before.

    ``set_policy(on_call=callback)`` installs a per-call hook invoked with the
    recorded call and the 1-based call number before the decision is produced:
    it can count calls, raise (policy outage → 503) or return a decision
    string (``"ALLOW"``/``"EXPLICIT_DENY"``).
    """

    def __init__(self) -> None:
        self.decision = "ALLOW"
        self.raises: Exception | None = None
        self.on_call: Callable[[dict[str, Any], int], Any] | None = None
        self.calls: list[dict[str, Any]] = []

    def _evaluate_group_permit(self, record: dict[str, Any]) -> str:
        """The store-independent stand-in for the five new Cedar permits."""
        principal = record.get("principal") or {}
        if principal.get("entityType") != "User":
            return "IMPLICIT_DENY"
        if "admin" in _roles_of(record):
            # adminFullAccess (principal is User && roles contains "admin").
            return "ALLOW"
        action = (record.get("action") or {}).get("actionId")
        resource = (record.get("resource") or {}).get("entityType")
        administered = _cedar_set(record, "administeredGroups")
        target = ((record.get("context") or {}).get("targetGroup") or {}).get(
            "string"
        )
        if action == "manageUserGroup":
            # No explicit permit: only the admin blanket (checked above).
            return "IMPLICIT_DENY"
        if action == "manageGroupMembership":
            return (
                "ALLOW"
                if target is not None and target in administered
                else "IMPLICIT_DENY"
            )
        if action == "readUserGroup":
            if resource == "UserGroupCollection":
                return "ALLOW" if administered else "IMPLICIT_DENY"
            if resource == "UserGroup":
                return (
                    "ALLOW"
                    if target is not None and target in administered
                    else "IMPLICIT_DENY"
                )
            return "IMPLICIT_DENY"
        if action == "searchDirectoryUsers":
            return (
                "ALLOW"
                if resource == "UserDirectory" and administered
                else "IMPLICIT_DENY"
            )
        if action == "readUserGroupAuthority":
            return (
                "ALLOW"
                if resource == "UserGroupAuthority"
                else "IMPLICIT_DENY"
            )
        return "IMPLICIT_DENY"

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        record = {
            "policy_store_id": policy_store_id,
            "principal": principal,
            "action": action,
            "resource": resource,
            "context": context,
            "entities": entities,
        }
        self.calls.append(record)
        if self.on_call is not None:
            outcome = self.on_call(record, len(self.calls))
            if isinstance(outcome, str):
                return IsAuthorizedResult(decision=outcome)
        if self.raises is not None:
            raise self.raises
        action_id = (action or {}).get("actionId")
        if self.decision == "ALLOW" and action_id in _GROUP_ACTIONS:
            return IsAuthorizedResult(decision=self._evaluate_group_permit(record))
        if self.decision == "ALLOW" and action_id in {"manageIdentity", "readAudit"}:
            # Delivered admin-only permits: adminFullAccess (User + admin).
            principal = record.get("principal") or {}
            if principal.get("entityType") == "User" and "admin" in _roles_of(record):
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        return IsAuthorizedResult(decision=self.decision)


#: Kept as an alias for the harness's historical name.
_AllowPolicyClient = _ScriptedPolicyClient


class _FakeCognito:
    """In-memory Cognito admin client (groups, memberships, disabled users)."""

    def __init__(self) -> None:
        self.groups: set[str] = set()
        self.memberships: dict[str, set[str]] = {}
        self.disabled: set[str] = set()
        self.users: dict[str, str] = {}

    def register_user(self, sub: str, username: str) -> None:
        self.users[sub] = username

    def username_for_sub(self, sub: str) -> str | None:
        return self.users.get(sub)

    def create_group(self, name: str) -> None:
        self.groups.add(name)

    def delete_group(self, name: str) -> None:
        self.groups.discard(name)

    def add_user_to_group(self, group_name: str, username: str) -> None:
        self.memberships.setdefault(group_name, set()).add(username)

    def remove_user_from_group(self, group_name: str, username: str) -> None:
        self.memberships.get(group_name, set()).discard(username)

    def admin_disable_user(self, username: str) -> dict[str, Any]:
        self.disabled.add(username)
        return {"Attributes": [{"Name": "sub", "Value": username}]}


class ContractDSQL(FakeDSQL):
    """FakeDSQL with the migrations' ``DEFAULT now()`` columns applied.

    The in-memory fake has no SQL column defaults; real DSQL fills
    ``created_at``/``updated_at``/``assigned_at`` (``DEFAULT now()``). The
    harness applies them on insert so serialized resources carry the
    contract-required timestamps.
    """

    _DEFAULT_NOW: ClassVar[dict[str, tuple[str, ...]]] = {
        "identity_role": ("created_at", "updated_at"),
        "identity_user_role": ("assigned_at",),
        "identity_user": ("created_at", "updated_at"),
        "identity_customer_assignment": ("assigned_at",),
        "identity_program_assignment": ("assigned_at",),
        "identity_demo_customer": (),
        "identity_demo_customer_record": ("created_at",),
        "identity_audit_entry": ("created_at",),
    }

    def _insert(self, match: Any, params: tuple[Any, ...]) -> Any:
        result = super()._insert(match, params)
        table = match.group("table")
        defaults = self._DEFAULT_NOW.get(table)
        if defaults and self.tables.get(table):
            row = self.tables[table][-1]
            now = datetime.now(UTC)
            for column in defaults:
                row.setdefault(column, now)
        return result


def _seed(conn: FakeDSQL) -> None:
    """Seed the demo inventory the handlers (and the contract examples) use."""
    conn.seed(
        "identity_role",
        [
            {
                "id": ROLE_ADMIN_ID,
                "name": "admin",
                "description": "Platform administrator.",
                "is_system": True,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": ROLE_PM_ID,
                "name": "customerProjectManager",
                "description": "Customer project manager.",
                "is_system": True,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "identity_demo_customer",
        [
            {"id": CUSTOMER_A_ID, "customer_key": "customer-a", "name": "Customer A"},
            {"id": CUSTOMER_B_ID, "customer_key": "customer-b", "name": "Customer B"},
        ],
    )
    conn.seed(
        "identity_demo_customer_record",
        [
            {
                "id": RECORD_A_ID,
                "customer_key": "customer-a",
                "title": "Acme — OTT security bundle, site 1",
                "payload": {"customer": "customer-a", "sample": True},
                "created_at": SEED_TS,
            },
            {
                "id": RECORD_B_ID,
                "customer_key": "customer-b",
                "title": "Globex — connectivity, site 1",
                "payload": {"customer": "customer-b", "sample": True},
                "created_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "identity_user",
        [
            {
                "id": uuid.UUID("11111111-0000-4000-8000-000000000001"),
                "user_id": "admin-contract-sub",
                "email": "admin@example.com",
                "status": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": uuid.UUID("11111111-0000-4000-8000-000000000002"),
                "user_id": "pm-contract-sub",
                "email": "pm@example.com",
                "status": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            # add-pm-assignment-and-checklists (task 5.1): a program manager
            # user for the programAssignment contract scenarios.
            {
                "id": uuid.UUID("11111111-0000-4000-8000-000000000003"),
                "user_id": "pgm-contract-sub",
                "email": "pgm@example.com",
                "status": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            # add-user-groups (task 8.1): group-admin, member-to-add, no-email
            # and disabled users for the group / search / security contract
            # cases.
            {
                "id": uuid.UUID("11111111-0000-4000-8000-000000000004"),
                "user_id": "group-admin-contract-sub",
                "email": "group-admin@example.com",
                "status": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": uuid.UUID("11111111-0000-4000-8000-000000000005"),
                "user_id": "pm-two-contract-sub",
                "email": "pm-two@example.com",
                "status": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": uuid.UUID("11111111-0000-4000-8000-000000000006"),
                "user_id": "noemail-contract-sub",
                "email": None,
                "status": "active",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": uuid.UUID("11111111-0000-4000-8000-000000000007"),
                "user_id": "disabled-contract-sub",
                "email": "disabled@example.com",
                "status": "disabled",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "identity_user_role",
        [
            {
                "id": USER_ROLE_ID,
                "user_id": "pm-contract-sub",
                "role_id": ROLE_PM_ID,
                "assigned_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "identity_customer_assignment",
        [
            {
                "id": ASSIGNMENT_ID,
                "user_id": "pm-contract-sub",
                "customer_key": "customer-a",
                "assigned_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "identity_audit_entry",
        [
            {
                "id": AUDIT_ID,
                "actor": "admin-contract-sub",
                "actor_kind": "user",
                "action": "assignment.create",
                "target": str(ASSIGNMENT_ID),
                "outcome": "success",
                "correlation_id": "corr-contract-seed",
                "created_at": SEED_TS,
            },
        ],
    )


_policy: _ScriptedPolicyClient | None = None
_conn: Any = None
_caller: Caller = ADMIN_CALLER
_pm_guard: _PmGuardDouble | None = None

#: add-user-groups fixtures (task 8.1 / 8.2 / 8.3): a group admin with no
#: admin role, a plain active user to add as a member, a user with no email
#: mirror row value (email NULL), and a disabled user.
GROUP_ADMIN_CALLER = Caller(
    kind="user", subject="group-admin-contract-sub", roles=()
)
PLAIN_USER_CALLER = Caller(
    kind="user", subject="pm-two-contract-sub", roles=("customerProjectManager",)
)
M2M_CLIENT_CALLER = Caller(
    kind="client", subject="client-contract-m2m", roles=()
)


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, Cognito and the deletion-guard
    double into the seams."""
    global _policy, _conn, _caller, _pm_guard
    conn = ContractDSQL()
    _seed(conn)
    deps.set_provider(FakeDSQLProvider(conn))
    _policy = _ScriptedPolicyClient()
    deps.set_vp_client(_policy)
    cognito = _FakeCognito()
    cognito.register_user("admin-contract-sub", "admin-contract")
    cognito.register_user("pm-contract-sub", "pm-contract")
    cognito.register_user("pgm-contract-sub", "pgm-contract")
    cognito.register_user("group-admin-contract-sub", "group-admin-contract")
    cognito.register_user("pm-two-contract-sub", "pm-two-contract")
    cognito.register_user("noemail-contract-sub", "noemail-contract")
    cognito.register_user("disabled-contract-sub", "disabled-contract")
    deps.set_cognito(cognito)
    # The group-deletion guard's healthy default: the parameter name, a
    # validated base URL and a project-management double answering 200 with
    # ``X-Total-Count: 0``. Installed through the task 3.3 seams (the SSM
    # resolver + the HTTP transport); no AWS call is made at import.
    os.environ[PM_GUARD_PARAMETER_ENV] = PM_GUARD_PARAMETER_NAME
    _pm_guard = _PmGuardDouble()
    pmc.reset_endpoint_cache()
    pmc.set_client(
        pmc.ProjectManagementClient(
            parameter_resolver=_pm_guard.get_parameter,
            transport=_pm_guard,
        )
    )
    _conn = conn
    _caller = ADMIN_CALLER


def dsql() -> Any:
    """The current in-memory DSQL connection (audit-row assertions)."""
    assert _conn is not None
    return _conn


def table_rows(table: str) -> list[dict[str, Any]]:
    """A snapshot of the rows in one fake table."""
    assert _conn is not None
    return [dict(row) for row in _conn.tables.get(table, [])]


def set_policy(
    decision: str | None = None,
    raises: Exception | None = None,
    on_call: Callable[[dict[str, Any], int], Any] | None = None,
) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → TMF 403; ``raises=<exception>`` → TMF 503
    (fail closed). ``on_call`` installs a per-call hook (call counting, outage
    injection or per-call decision override). ``reset_harness()`` restores the
    default ALLOW and clears the hook.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises
    if on_call is not None:
        _policy.on_call = on_call


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the group-admin / non-admin /
    M2M legs)."""
    global _caller
    _caller = caller


# --------------------------------------------------------------------------
# The group-deletion guard scripting helpers (task 8.1)
# --------------------------------------------------------------------------


def pm_guard() -> _PmGuardDouble:
    """The active deletion-guard double (SSM resolver + HTTP transport)."""
    assert _pm_guard is not None
    return _pm_guard


def pm_guard_requests() -> list[dict[str, Any]]:
    """Every outbound request the guard made (URL and headers, incl. the
    forwarded ``Authorization``) — empty when no token was sent."""
    return pm_guard().requests


def pm_guard_parameter_calls() -> list[str]:
    """Every SSM parameter name the guard read."""
    return pm_guard().parameter_calls


def set_pm_endpoint_parameter(value: Any) -> None:
    """Script the SSM ``GetParameter`` value and drop the cached base URL."""
    guard = pm_guard()
    guard.parameter_value = value
    guard.parameter_error = None
    pmc.reset_endpoint_cache()


def set_pm_endpoint_parameter_error(exc: BaseException) -> None:
    """Script an SSM read failure (503 ``The policy configuration is
    unavailable``) and drop the cached base URL."""
    guard = pm_guard()
    guard.parameter_error = exc
    pmc.reset_endpoint_cache()


def unset_pm_endpoint_parameter_env() -> None:
    """Simulate a missing ``GALAXY_PM_API_ENDPOINT_PARAMETER`` env var."""
    os.environ.pop(PM_GUARD_PARAMETER_ENV, None)
    pmc.reset_endpoint_cache()


def restore_pm_endpoint_parameter_env() -> None:
    """Restore the healthy ``GALAXY_PM_API_ENDPOINT_PARAMETER`` env var."""
    os.environ[PM_GUARD_PARAMETER_ENV] = PM_GUARD_PARAMETER_NAME
    pmc.reset_endpoint_cache()


def set_pm_guard_empty() -> None:
    """The healthy guard: 200 with ``X-Total-Count: 0`` and an empty list."""
    pm_guard().script_empty()


def set_pm_guard_projects(
    projects: Iterable[Any], *, total: int | None = None
) -> None:
    """Script a non-empty 200 collection (pairs or dicts of id/name; a larger
    ``total`` exercises the bounded ``and N more`` message)."""
    pm_guard().script_projects(projects, total=total)


def set_pm_guard_status(status: int) -> None:
    """Script a non-200 status (401/403/404/500) → 503, no token retry."""
    pm_guard().script_status(status)


def set_pm_guard_body(
    body: bytes | str,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> None:
    """Script a literal response body/headers (malformed body, missing
    ``X-Total-Count``)."""
    pm_guard().script_body(body, status=status, headers=headers)


def set_pm_guard_raises(exc: BaseException | None) -> None:
    """Script a transport exception (connection error / timeout)."""
    if exc is None:
        pm_guard().raises = None
    else:
        pm_guard().script_raises(exc)


def set_pm_guard_timeout() -> None:
    """Script a read timeout → 503 unreachable."""
    pm_guard().script_timeout()


def set_pm_guard_redirect(location: str = "https://evil.example/next") -> None:
    """Script a 302 redirect (must never be followed; no request to the
    location)."""
    pm_guard().script_redirect(location)


def set_pm_guard_malformed_body() -> None:
    """Script a malformed JSON body with a non-zero total → 503."""
    pm_guard().script_malformed_body()


def seed_group(
    name: str,
    *,
    admins: Iterable[str] = (),
    members: Iterable[str] = (),
    covered_customers: Iterable[str] = (),
) -> uuid.UUID:
    """Seed one user group with its admins, members and covered customers."""
    assert _conn is not None
    return _conn.seed_user_group(
        name,
        admins=list(admins),
        members=list(members),
        covered_customers=list(covered_customers),
    )


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded DSQL + Cognito) so every
    contract test starts from a clean inventory.

    Per-operation isolation (test-4): without this, one operation's writes
    (created roles/assignments, Cognito groups, idempotency records) leak into
    the next operation's generated cases and the suite's result depends on the
    run order. The policy client is stateless and the caller injection is a
    one-time module patch, so neither needs resetting here.
    """
    _install_fakes()


def _inject_caller() -> None:
    """Replace JWT verification with the fixed verified caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after parsing;
    the fake stages the caller in the verified-caller contextvar exactly like
    the real one (the wiring is proven in py-common's test_auth/test_handler).

    It still mirrors the deployed behaviour for a **missing** bearer token:
    no ``Authorization: Bearer …`` header raises the TMF 401 ``MissingToken``
    (so the contract's 401 path and Schemathesis's negative-auth checks see
    the deployed behaviour). The token's *content* is not verified here —
    signature/expiry/audience validation is proven in py-common's unit suites.
    """
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def fake_authenticate(event: Any, config: Any) -> Caller:
        raw = event.get("headers") if isinstance(event, dict) else None
        lowered = (
            {str(k).lower(): str(v) for k, v in raw.items()}
            if isinstance(raw, dict)
            else {}
        )
        authorization = lowered.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
        auth_module._current_caller.set(_caller)
        return _caller

    auth_module_handler = sys.modules["galaxy_common.handler"]
    auth_module_handler.authenticate = fake_authenticate  # type: ignore[attr-defined]


#: Kept as an alias for the historical private name.
_inject_admin_caller = _inject_caller


@contextlib.contextmanager
def caller_injection() -> Iterable[None]:
    """Make the identity-access caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate`` with
    its own fake and the last-imported harness wins process-wide; this
    re-applies the identity-access injection for the wrapped block and restores
    the previous ``authenticate`` afterwards (the m-0200 lesson, the same
    pattern as ``party_account_wsgi.caller_injection``).
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    _inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "identity-access.yaml"
_SPEC_BODY = _SPEC_PATH.read_bytes()


def _proxy_event(environ: WSGIEnvironment) -> dict[str, Any]:
    """Build an API Gateway HTTP API v2 proxy event from the WSGI environment."""
    headers = {
        key[len("HTTP_") :].replace("_", "-").lower(): value
        for key, value in environ.items()
        if key.startswith("HTTP_")
    }
    if "CONTENT_TYPE" in environ:
        headers["content-type"] = environ["CONTENT_TYPE"]
    body = environ.get("wsgi.input")
    body_str: str | None = None
    is_base64 = False
    if body is not None:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > 0:
            raw = body.read(length)
            try:
                body_str = raw.decode("utf-8")
            except UnicodeDecodeError:
                # Mirror API Gateway HTTP API: a request body that is not valid
                # UTF-8 is delivered base64-encoded with isBase64Encoded=true.
                # The handler's parse_request decodes it and answers a TMF 400
                # for a body that is not valid JSON — a malformed body is a
                # client error, never a 500 (a strict .decode("utf-8") here
                # would raise UnicodeDecodeError and surface as ST101).
                body_str = base64.b64encode(raw).decode("ascii")
                is_base64 = True
    event: dict[str, Any] = {
        "requestContext": {
            "http": {
                "method": environ.get("REQUEST_METHOD", "GET"),
                "path": environ.get("PATH_INFO", "/"),
            }
        },
        "headers": headers,
        "rawQueryString": environ.get("QUERY_STRING", ""),
        "body": body_str,
    }
    if is_base64:
        event["isBase64Encoded"] = True
    return event


def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
    """WSGI entrypoint: invoke the Lambda router and return its proxy result.

    Also serves the contract document itself at ``/openapi.json`` so
    Schemathesis can load the spec through this app.
    """
    path = environ.get("PATH_INFO", "/")
    if path == "/openapi.json":
        start_response("200 OK", [("content-type", "application/yaml")])
        return [_SPEC_BODY]
    result = router.handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    try:
        status_line = f"{status_code} {http.HTTPStatus(status_code).phrase}"
    except ValueError:
        status_line = f"{status_code} Status"
    headers = [
        (str(key), str(value)) for key, value in (result.get("headers") or {}).items()
    ]
    start_response(status_line, headers)
    body = result.get("body") or ""
    return [body.encode("utf-8")]


# --------------------------------------------------------------------------
# Direct-call helper for the explicit (non-Schemathesis) shape tests
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CallResult:
    """The outcome of one harness call: status, headers and parsed body."""

    status: int
    headers: dict[str, str]
    body: Any

    @property
    def json(self) -> Any:
        return self.body


def call(
    method: str,
    path: str,
    *,
    headers: dict[str, str | None] | None = None,
    json_body: Any = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the identity router directly and return the parsed result.

    The default headers carry a bearer token (the harness injects the admin
    caller); pass ``headers={"Authorization": None}`` to send no bearer and
    exercise the 401 path.
    """
    import json as _json

    query = ""
    if "?" in path:
        path, _, query = path.partition("?")

    payload = _json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    environ: WSGIEnvironment = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "wsgi.input": io.BytesIO(payload),
    }
    all_headers: dict[str, str | None] = {"Authorization": "Bearer contract-token"}
    if headers:
        all_headers.update(headers)
    for key, value in all_headers.items():
        if value is None:
            continue
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    if payload:
        environ["CONTENT_LENGTH"] = str(len(payload))
        environ["CONTENT_TYPE"] = content_type

    result = router.handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    raw = result.get("body") or ""
    try:
        parsed: Any = _json.loads(raw) if raw else None
    except _json.JSONDecodeError:
        parsed = raw
    response_headers = {
        str(key).lower(): str(value)
        for key, value in (result.get("headers") or {}).items()
    }
    return CallResult(status=status_code, headers=response_headers, body=parsed)
