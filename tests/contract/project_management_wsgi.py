"""WSGI adapter that serves the project-management Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``project_management.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/project-management.yaml`` without AWS or a
running server (the ``party_account_wsgi.py`` pattern).

The harness runs a *healthy admin* configuration by default:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/wrong-
  audience tokens are unreachable here by design (the token content is not
  verified) — they are covered by the unit suites. :func:`set_caller` switches
  the injected principal (the PM / order-operations / M2M callers for the
  scoping and machine-caller legs);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract/security test modules script
  ``EXPLICIT_DENY`` (→ 403) and a raise (→ 503 fail closed) for the explicit
  shape tests. The **real-Cedar** verification of the deployed policy set
  (T1/T2/T8) is ``tests/security/test_project_management_security.py``;
- DSQL is the service's in-memory fake
  (``services/project-management/tests/fakedb.py``, loaded under a unique
  module name so it cannot collide with the other harnesses' ``fakedb``),
  seeded with the demo projection (two customers — ``c-1`` assigned to the PM
  fixture, ``c-2`` unassigned — each with a project, sites, an order link,
  order items, a milestone, a RAID item and a task) and the PM→c-1
  assignment;
- the hub publisher is a fake that collects envelopes;
- the product-order and party-account clients and the event-dedupe table are
  fakes (the router handlers never reach them — the consumer does; they are
  wired so the security suite can drive the consumer through the same fakes);
- the S3 client is a fake (``_FakeS3`` — records the report export's
  ``PutObject`` and presign, and serves the document staging/final objects
  for the add-project-documents-and-notes upload legs: ``head_object`` /
  ``copy_object`` / ``delete_object`` over a ``staged`` dict;
  ``DOCUMENTS_BUCKET_NAME`` points at a contract-private bucket name);
- the SSM client is a fake (``_FakeSSM`` — the upload-policy parameter with
  the design's default policy; ``set_upload_policy`` scripts variants and
  ``fail_with`` scripts the cold-start fail-closed leg);
- the Secrets Manager seam is a sentinel fake (never reached — the publisher
  is faked, so the M2M token path is not exercised here; it is covered by
  ``services/project-management/tests/test_m2m.py`` and the security suite);
- the idempotency table is a moto-backed DynamoDB created by the test module's
  module-scoped fixture (its own table name, isolated from the other
  harnesses'). ``IDEMPOTENCY_TABLE_NAME`` is deliberately NOT set at import (a
  shared global other modules read — the CPQ-harness rule); each test module
  sets/restores it around its own runs.
"""

from __future__ import annotations

import base64
import contextlib
import http
import importlib.util
import io
import os
import sys
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the service source importable without `uv sync` in the service (same
# convention as the other harnesses). The service's test-only fakedb is
# loaded below under a UNIQUE module name — several services ship a
# ``tests/fakedb.py`` and a plain ``import fakedb`` would collide in one
# pytest process.
sys.path.insert(0, str(ROOT / "services" / "project-management" / "src"))

# Environment the handlers read at import — set BEFORE importing
# project_management.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault(
    "GALAXY_AUTH_AUDIENCE", "client-web,client-project-management-m2m"
)
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-project-management-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-project-management-contract"
)
# The consumer's dedupe table (consumer.py fails fast at import when it is
# missing — S-3); the harness's fake dedupe table is keyed by this name.
os.environ.setdefault("EVENT_DEDUPE_TABLE_NAME", "galaxy-event-dedupe")
# The report export's documents bucket (add-project-reporting-and-appointments
# — the router role's grant is scoped to its ``project-reports/*`` prefix; the
# presigned URL is signed with the fake S3 below, never a real bucket).
os.environ.setdefault("DOCUMENTS_BUCKET_NAME", "galaxy-dev-documents-contract")
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "project-management" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "project_management_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from project_management import deps, router
from project_management import upload_policy as _upload_policy

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the test modules' moto fixtures create. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-pm-contract"

#: The verified admin caller every contract request runs as by default
#: (JWT is injected, not verified — see module docstring).
ADMIN_CALLER = Caller(kind="user", subject="admin-contract-sub", roles=("admin",))

#: A user holding only the customer-project-manager role (assigned to ``c-1``
#: only — the seeded ``identity_customer_assignment`` row).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

#: A user holding only the order-operations role (assigned to ``c-1``).
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)

#: A user with NO project role (the write-deny leg — T1/T2).
NO_ROLE_CALLER = Caller(kind="user", subject="plain-contract-sub", roles=())

#: add-pm-assignment-and-checklists (12.2–12.6): a second active project
#: manager covering both seeded customers (a valid assign/transfer target for
#: either project), a program manager and an internal-read-only caller.
PM_SECOND_SUB = "pm-second"
PGM_SUB = "pgm-contract-sub"
INTERNAL_READ_ONLY_SUB = "ro-contract-sub"
PGM_CALLER = Caller(kind="user", subject=PGM_SUB, roles=("programManager",))
INTERNAL_READ_ONLY_CALLER = Caller(
    kind="user", subject=INTERNAL_READ_ONLY_SUB, roles=("internalReadOnly",)
)

#: assign-projects-through-user-groups (task 8.2 / design › Test doubles): the
#: user-group directory fixtures — a group admin and a group member (both
#: active project managers, neither with a direct customer assignment by
#: default), a user with neither a recorded name nor an email
#: (``pm-noemail``), a user with a recorded display name and a deactivated
#: user. The two groups exist in the seed; their admins, members and covered
#: customers are seeded per test through :func:`seed_group`.
GROUP_ADMIN_SUB = "group-admin-contract-sub"
GROUP_MEMBER_SUB = "group-member-contract-sub"
PM_NOEMAIL_SUB = "pm-noemail"
PM_RECORDED_SUB = "pm-recorded"
DISABLED_SUB = "u-9"
GROUP_ADMIN_CALLER = Caller(
    kind="user", subject=GROUP_ADMIN_SUB, roles=("customerProjectManager",)
)
GROUP_MEMBER_CALLER = Caller(
    kind="user", subject=GROUP_MEMBER_SUB, roles=("customerProjectManager",)
)
#: The two user groups the contract examples name.
GROUP_G1_ID = uuid.UUID("5f5b1f42-0000-4000-8000-000000000101")
GROUP_G2_ID = uuid.UUID("5f5b1f42-0000-4000-8000-000000000102")
GROUP_G1_NAME = "Connectivity PMs"
GROUP_G2_NAME = "Field Services"

#: The project-management M2M publisher client (the named-Client publish
#: binding — T8).
PM_M2M_CALLER = Caller(kind="client", subject="client-project-management-m2m", roles=())

#: ANY OTHER Client principal — the named-Client permit must NOT cover it
#: (T8: never a blanket ``principal is Client`` grant).
OTHER_CLIENT_CALLER = Caller(kind="client", subject="client-someone-else-m2m", roles=())

# Fixed seed ids (stable across runs; the contract never asserts specific ids).
CUSTOMER_A = "c-1"  # the PM fixture's assigned customer
CUSTOMER_B = "c-2"  # unassigned — the deny leg

PROJ_A_ID = uuid.UUID("a1000000-0000-4000-8000-000000000001")
PROJ_B_ID = uuid.UUID("a1000000-0000-4000-8000-000000000002")
SITE_A1_ID = uuid.UUID("a1000000-0000-4000-8000-000000000011")
SITE_A2_ID = uuid.UUID("a1000000-0000-4000-8000-000000000012")
SITE_B1_ID = uuid.UUID("a1000000-0000-4000-8000-000000000021")
ORDER_A_ID = uuid.UUID("a1000000-0000-4000-8000-000000000101")
ORDER_B_ID = uuid.UUID("a1000000-0000-4000-8000-000000000102")
OI_1_ID = uuid.UUID("a1000000-0000-4000-8000-000000000201")
OI_9_ID = uuid.UUID("a1000000-0000-4000-8000-000000000202")
OI_B1_ID = uuid.UUID("a1000000-0000-4000-8000-000000000211")
MS_A_ID = uuid.UUID("a1000000-0000-4000-8000-000000000301")
MS_B_ID = uuid.UUID("a1000000-0000-4000-8000-000000000302")
RA_1_ID = uuid.UUID("a1000000-0000-4000-8000-000000000401")
RA_2_ID = uuid.UUID("a1000000-0000-4000-8000-000000000402")
TASK_1_ID = uuid.UUID("a1000000-0000-4000-8000-000000000501")
TASK_2_ID = uuid.UUID("a1000000-0000-4000-8000-000000000502")
SEED_TS = datetime(2026, 12, 6, 18, 0, 0, tzinfo=UTC)
DUE_TS = datetime(2027, 3, 31, 0, 0, 0, tzinfo=UTC)


#: The additive group-related (action, resource) decisions the store-independent
#: stand-in evaluates (design › Security and IAM › Cedar policies): the five
#: new project-management permits and the no-permit ``GroupTarget`` resource.
_GROUP_DECISIONS = frozenset(
    {
        ("manageProjectAssignment", "GroupQueue"),
        ("manageProjectAssignment", "GroupTarget"),
        ("readProjectData", "GroupQueue"),
        ("readAssignmentTarget", "AssignmentTarget"),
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


def _cedar_string(record: dict[str, Any], key: str) -> str | None:
    value = (record.get("context") or {}).get(key)
    if isinstance(value, dict) and "string" in value:
        return str(value["string"])
    return None


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(decision=...)`` scripts an ``EXPLICIT_DENY`` (→ 403) and
    ``set_policy(raises=...)`` scripts an unavailable policy service (→ 503
    fail closed). The default is an explicit ALLOW.

    For the five additive group-related decisions (task 8.2) the default
    ALLOW is replaced by a **store-independent stand-in for the deployed
    Cedar permits** (assign-projects-through-user-groups, task 6.2): admin via
    ``adminFullAccess``; a plain User only when the matching permit's context
    conditions hold (``GroupQueue`` claim/assign, ``GroupQueue`` named and
    collection read, ``AssignmentTarget`` read); ``GroupTarget`` has no permit
    so only the admin blanket allows it; any Client is denied by ``principal
    is User``. Every delivered decision stays ALLOW as before.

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

    def _evaluate_group_decision(self, record: dict[str, Any]) -> str:
        """The store-independent stand-in for the five new Cedar permits."""
        principal = record.get("principal") or {}
        if principal.get("entityType") != "User":
            return "IMPLICIT_DENY"
        if "admin" in _roles_of(record):
            # adminFullAccess (principal is User && roles contains "admin").
            return "ALLOW"
        action = (record.get("action") or {}).get("actionId")
        resource = (record.get("resource") or {}).get("entityType")
        target_group = _cedar_string(record, "targetGroup")
        has_target_group = "targetGroup" in (record.get("context") or {})
        context = record.get("context") or {}
        administered = _cedar_set(record, "administeredGroups")
        members = _cedar_set(record, "memberGroups")
        target_users = _cedar_set(record, "targetUserGroups")
        if action == "manageProjectAssignment" and resource == "GroupQueue":
            # Claim permit: memberGroups contains targetGroup and no
            # targetUserGroups key (m-5834 claim/assignment separation).
            if (
                "targetGroup" in context
                and "memberGroups" in context
                and "targetUserGroups" not in context
                and target_group is not None
                and target_group in members
            ):
                return "ALLOW"
            # Assign permit: administeredGroups and targetUserGroups both
            # contain targetGroup.
            if (
                "targetGroup" in context
                and "administeredGroups" in context
                and "targetUserGroups" in context
                and target_group is not None
                and target_group in administered
                and target_group in target_users
            ):
                return "ALLOW"
            return "IMPLICIT_DENY"
        if action == "manageProjectAssignment" and resource == "GroupTarget":
            # No permit names GroupTarget — only the admin blanket allows.
            return "IMPLICIT_DENY"
        if action == "readProjectData" and resource == "GroupQueue":
            if has_target_group:
                return (
                    "ALLOW"
                    if target_group is not None
                    and (target_group in administered or target_group in members)
                    else "IMPLICIT_DENY"
                )
            # Collection form: at least one membership or administration
            # (`!isEmpty()` guarded by `context has`).
            return "ALLOW" if (administered or members) else "IMPLICIT_DENY"
        if action == "readAssignmentTarget" and resource == "AssignmentTarget":
            return (
                "ALLOW"
                if has_target_group
                and target_group is not None
                and target_group in administered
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
        key = (
            (action or {}).get("actionId"),
            (resource or {}).get("entityType"),
        )
        if self.decision == "ALLOW" and key in _GROUP_DECISIONS:
            return IsAuthorizedResult(decision=self._evaluate_group_decision(record))
        return IsAuthorizedResult(decision=self.decision)


class _FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class _FakeOrderClient:
    """The product-order read fake (the consumer's M2M read-back seam)."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.fail_with: Exception | None = None
        self.requested: list[str] = []

    def get_order(self, order_id: str) -> dict[str, Any]:
        self.requested.append(order_id)
        if self.fail_with is not None:
            raise self.fail_with
        if order_id not in self.orders:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{order_id}' does not exist",
            )
        return self.orders[order_id]


class _FakePartyClient:
    """The party-account customer-resolution fake (design §3 step 2 / D12)."""

    def __init__(self) -> None:
        self.resolved: dict[str, tuple[str, str | None]] = {}
        self.fail_with: Exception | None = None
        self.requested: list[str] = []

    def resolve_customer(self, external_id: str) -> tuple[str, str | None]:
        self.requested.append(external_id)
        if self.fail_with is not None:
            raise self.fail_with
        return self.resolved.get(external_id, (external_id, None))


class _FakeDedupeTable:
    """The event-dedupe table fake (the service's claim pattern)."""

    def __init__(self) -> None:
        self.claims: set[str] = set()

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        from botocore.exceptions import ClientError

        key = str(Item["consumer_event_id"])
        if key in self.claims:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
            )
        self.claims.add(key)

    def delete_item(self, *, Key: dict[str, Any]) -> None:
        self.claims.discard(str(Key["consumer_event_id"]))


class _FakeDynamoResource:
    """The boto3 DynamoDB **resource** fake (``Table(name)`` surface)."""

    def __init__(self) -> None:
        self.tables: dict[str, _FakeDedupeTable] = {}

    def Table(self, name: str) -> _FakeDedupeTable:
        return self.tables.setdefault(name, _FakeDedupeTable())


class _FakeS3:
    """The S3 seam fake for the report export (add-project-reporting-and-
    appointments) and the document upload legs (add-project-documents-and-
    notes): records the ``PutObject`` and the presign calls, serves the
    document **staging** objects (``staged``: key → (body, mime)) for the
    confirm leg's ``HeadObject``, and records the copy/delete calls. No AWS,
    no real bucket. The presigned URLs it returns are deterministic
    stand-ins (the contract tests assert their shape and TTL, never fetch
    them)."""

    def __init__(self) -> None:
        #: report-export artifacts: key → body bytes
        self.objects: dict[str, bytes] = {}
        #: document staging objects: key → (body bytes, mime type)
        self.staged: dict[str, tuple[bytes, str]] = {}
        self.presigns: list[dict[str, Any]] = []
        self.head_calls: list[str] = []
        self.copies: list[tuple[str, str]] = []
        self.deletes: list[str] = []

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str
    ) -> None:
        self.objects[Key] = Body

    def stage_object(self, *, key: str, body: bytes, mime: str) -> None:
        """Seed a staging object (the test stands in for the browser PUT)."""
        self.staged[key] = (body, mime)

    def generate_presigned_url(
        self,
        method: str,
        Params: dict[str, Any] | None = None,
        ExpiresIn: int | None = None,
    ) -> str:
        params = Params or {}
        self.presigns.append(
            {"method": method, "params": params, "expires_in": ExpiresIn}
        )
        return (
            f"https://{params.get('Bucket')}.s3.us-east-2.amazonaws.com/"
            f"{params.get('Key')}?X-Amz-Expires={ExpiresIn}"
        )

    def presign_keys(self, method: str) -> list[str | None]:
        """The keys of the presign calls for one method (the fail-closed
        'no presign call' assertions)."""
        return [
            str(entry["params"].get("Key"))
            for entry in self.presigns
            if entry["method"] == method
        ]

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.head_calls.append(Key)
        if Key not in self.staged:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject"
            )
        body, mime = self.staged[Key]
        return {"ContentLength": len(body), "ContentType": mime}

    def copy_object(self, *, Bucket: str, Key: str, CopySource: dict[str, str]) -> None:
        source = str(CopySource["Key"])
        self.copies.append((source, Key))
        if source in self.staged:
            body, _mime = self.staged[source]
            self.objects[Key] = body

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.deletes.append(Key)
        self.staged.pop(Key, None)
        self.objects.pop(Key, None)


#: The design's default upload policy (design › Configuration): 25 MB, the
#: office/image/PDF allow-list, no custom types.
DEFAULT_UPLOAD_POLICY: dict[str, Any] = {
    "maxFileSizeBytes": 26214400,
    "allowedMimeTypes": [
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "image/png",
        "image/jpeg",
        "text/plain",
        "text/csv",
    ],
    "customDocumentTypes": [],
}


class _FakeSSM:
    """The SSM Parameter Store fake for the upload policy (the design's
    cache-bypass seam): a scriptable ``document-policy`` parameter value and
    failure. ``fail_with`` scripts the cold-start fail-closed leg (503
    ``PolicyUnavailable``)."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.policy = policy or dict(DEFAULT_UPLOAD_POLICY)
        self.fail_with: Exception | None = None
        self.calls: list[str] = []

    def get_parameter(self, *, Name: str) -> dict[str, Any]:
        import json

        self.calls.append(Name)
        if self.fail_with is not None:
            raise self.fail_with
        return {"Parameter": {"Value": json.dumps(self.policy)}}


def _seed(conn: Any) -> None:
    """Seed the demo projection the handlers (and the contract examples) use.

    Two customers: ``c-1`` (the PM fixture's assigned customer) and ``c-2``
    (unassigned — the deny leg). Each carries a project, sites, an order link
    with order items, a milestone, a RAID item and a task — enough for every
    one of the 16 operations to answer a realistic 200.
    """
    conn.seed(
        "identity_role",
        [
            {"id": "role-admin", "name": "admin"},
            {"id": "role-pm", "name": "customerProjectManager"},
            {"id": "role-pgm", "name": "programManager"},
            {"id": "role-ro", "name": "internalReadOnly"},
            {"id": "role-ops", "name": "orderOperations"},
        ],
    )
    conn.seed(
        "identity_user",
        [
            {
                "user_id": ADMIN_CALLER.subject,
                "email": "admin@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": PM_CALLER.subject,
                "email": "pm@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": ORDER_OPERATIONS_CALLER.subject,
                "email": "ops@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": NO_ROLE_CALLER.subject,
                "email": "plain@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": PM_SECOND_SUB,
                "email": "pm-second@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": PGM_SUB,
                "email": "pgm@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": INTERNAL_READ_ONLY_SUB,
                "email": "ro@example.com",
                "display_name": None,
                "status": "active",
            },
            # assign-projects-through-user-groups (task 8.2): the group
            # fixtures — a group admin and a group member (active project
            # managers with no direct assignment), a user with neither a
            # recorded name nor an email (display: identifier), a user with a
            # recorded display name (display: recorded name over the email),
            # and a deactivated project manager.
            {
                "user_id": GROUP_ADMIN_SUB,
                "email": "group-admin@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": GROUP_MEMBER_SUB,
                "email": "group-member@example.com",
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": PM_NOEMAIL_SUB,
                "email": None,
                "display_name": None,
                "status": "active",
            },
            {
                "user_id": PM_RECORDED_SUB,
                "email": "recorded@example.com",
                "display_name": "Recorded Name",
                "status": "active",
            },
            {
                "user_id": DISABLED_SUB,
                "email": "u-9@example.com",
                "display_name": None,
                "status": "disabled",
            },
        ],
    )
    conn.seed(
        "identity_user_role",
        [
            {"user_id": PM_CALLER.subject, "role_id": "role-pm"},
            {"user_id": PM_SECOND_SUB, "role_id": "role-pm"},
            {"user_id": PGM_SUB, "role_id": "role-pgm"},
            {"user_id": INTERNAL_READ_ONLY_SUB, "role_id": "role-ro"},
            {"user_id": ORDER_OPERATIONS_CALLER.subject, "role_id": "role-ops"},
            {"user_id": GROUP_ADMIN_SUB, "role_id": "role-pm"},
            {"user_id": GROUP_MEMBER_SUB, "role_id": "role-pm"},
            {"user_id": PM_NOEMAIL_SUB, "role_id": "role-pm"},
            {"user_id": PM_RECORDED_SUB, "role_id": "role-pm"},
            {"user_id": DISABLED_SUB, "role_id": "role-pm"},
        ],
    )
    # The two user groups the contract examples name ("Connectivity PMs" and
    # "Field Services"); their admins, members and covered customers are seeded
    # per test through :func:`seed_group` so no delivered seed's coverage or
    # counts change.
    conn.seed(
        "identity_user_group",
        [
            {
                "id": GROUP_G1_ID,
                "name": GROUP_G1_NAME,
                "name_normalized": GROUP_G1_NAME.casefold(),
            },
            {
                "id": GROUP_G2_ID,
                "name": GROUP_G2_NAME,
                "name_normalized": GROUP_G2_NAME.casefold(),
            },
        ],
    )
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": PM_CALLER.subject, "customer_key": CUSTOMER_A},
            {"user_id": ORDER_OPERATIONS_CALLER.subject, "customer_key": CUSTOMER_A},
            # pm-second is an active PM covering both seeded customers (a valid
            # manual assign/transfer target for either project).
            {"user_id": PM_SECOND_SUB, "customer_key": CUSTOMER_A},
            {"user_id": PM_SECOND_SUB, "customer_key": CUSTOMER_B},
        ],
    )
    conn.seed(
        "project_customer_project",
        [
            {
                "id": PROJ_A_ID,
                "customer_external_id": CUSTOMER_A,
                "name": "Acme enterprise rollout",
                "description": "Acme multi-site program.",
                "state": "active",
                "source": "orderFeed",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": PROJ_B_ID,
                "customer_external_id": CUSTOMER_B,
                "name": "Globex rollout",
                "description": None,
                "state": "active",
                "source": "orderFeed",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "project_site",
        [
            {
                "id": SITE_A1_ID,
                "customer_project_id": PROJ_A_ID,
                "site_code": "site-a",
                "site_name": "Acme HQ",
                "place_ref": {"code": "site-a"},
                "rolled_up_status": "pending",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": SITE_A2_ID,
                "customer_project_id": PROJ_A_ID,
                "site_code": "site-b",
                "site_name": "Acme Branch",
                "place_ref": {"code": "site-b"},
                "rolled_up_status": "pending",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": SITE_B1_ID,
                "customer_project_id": PROJ_B_ID,
                "site_code": "site-g",
                "site_name": "Globex HQ",
                "place_ref": {"code": "site-g"},
                "rolled_up_status": "pending",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "project_order",
        [
            {
                "id": ORDER_A_ID,
                "customer_project_id": PROJ_A_ID,
                "order_id": "po-1",
                "order_state": "acknowledged",
                "requested_completion_date": DUE_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": ORDER_B_ID,
                "customer_project_id": PROJ_B_ID,
                "order_id": "po-2",
                "order_state": "acknowledged",
                "requested_completion_date": DUE_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "project_order_site",
        [
            {"order_project_id": ORDER_A_ID, "site_id": SITE_A1_ID},
            {"order_project_id": ORDER_A_ID, "site_id": SITE_A2_ID},
            {"order_project_id": ORDER_B_ID, "site_id": SITE_B1_ID},
        ],
    )
    conn.seed(
        "project_order_item",
        [
            {
                "id": OI_1_ID,
                "order_project_id": ORDER_A_ID,
                "order_item_id": "oi-1",
                "state": "acknowledged",
                "jeopardy": False,
                "jeopardy_reason": None,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": OI_9_ID,
                "order_project_id": ORDER_A_ID,
                "order_item_id": "oi-9",
                "state": "acknowledged",
                "jeopardy": False,
                "jeopardy_reason": None,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": OI_B1_ID,
                "order_project_id": ORDER_B_ID,
                "order_item_id": "oi-b1",
                "state": "acknowledged",
                "jeopardy": False,
                "jeopardy_reason": None,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "project_milestone",
        [
            {
                "id": MS_A_ID,
                "customer_project_id": PROJ_A_ID,
                "order_project_id": ORDER_A_ID,
                "name": "Acme go-live",
                "due_date": DUE_TS,
                "state": "pending",
                "jeopardy": False,
                "jeopardy_reason": None,
                "achieved_at": None,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": MS_B_ID,
                "customer_project_id": PROJ_B_ID,
                "order_project_id": ORDER_B_ID,
                "name": "Globex go-live",
                "due_date": DUE_TS,
                "state": "pending",
                "jeopardy": False,
                "jeopardy_reason": None,
                "achieved_at": None,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "project_ra_item",
        [
            {
                "id": RA_1_ID,
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "ra_type": "risk",
                "title": "Site-access window unconfirmed",
                "description": None,
                "owner": "pm-1",
                "status": "open",
                "due_date": None,
                "transitions": [],
                "created_by": "pm-contract-sub",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": RA_2_ID,
                "customer_project_id": PROJ_B_ID,
                "site_id": None,
                "ra_type": "risk",
                "title": "Globex access risk",
                "description": None,
                "owner": "pm-2",
                "status": "open",
                "due_date": None,
                "transitions": [],
                "created_by": "pm-contract-sub",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "project_task",
        [
            {
                "id": TASK_1_ID,
                "customer_project_id": PROJ_A_ID,
                "site_id": SITE_A1_ID,
                "title": "Schedule site survey",
                "description": None,
                "owner": "pm-1",
                "status": "open",
                "due_date": DUE_TS,
                "transitions": [],
                "created_by": "pm-contract-sub",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": TASK_2_ID,
                "customer_project_id": PROJ_B_ID,
                "site_id": SITE_B1_ID,
                "title": "Globex survey",
                "description": None,
                "owner": "pm-2",
                "status": "open",
                "due_date": DUE_TS,
                "transitions": [],
                "created_by": "pm-contract-sub",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )


_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_order_client: _FakeOrderClient | None = None
_party_client: _FakePartyClient | None = None
_dedupe: _FakeDynamoResource | None = None
_s3: _FakeS3 | None = None
_ssm: _FakeSSM | None = None
_conn: Any = None
_caller: Caller = ADMIN_CALLER


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher and clients."""
    global _policy, _publisher, _order_client, _party_client, _dedupe, _s3, _ssm, _conn
    conn = _fakedb.FakeDSQL()
    _seed(conn)
    deps.set_provider(_fakedb.FakeDSQLProvider(conn))
    _policy = _ScriptedPolicyClient()
    deps.set_vp_client(_policy)
    _publisher = _FakePublisher()
    deps.set_publisher(_publisher)
    _order_client = _FakeOrderClient()
    deps.set_order_client(_order_client)
    _party_client = _FakePartyClient()
    deps.set_party_client(_party_client)
    _dedupe = _FakeDynamoResource()
    deps.set_dedupe_client(_dedupe)
    _s3 = _FakeS3()
    deps.set_s3(_s3)
    _ssm = _FakeSSM()
    deps.set_ssm(_ssm)
    _conn = conn
    # The upload-policy reader caches per execution environment — drop it so
    # the fresh fake SSM is read (the design's cache-bypass hook for tests).
    _upload_policy.reset_policy_reader()


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded DSQL) so every contract test
    starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    projects, RAID items, tasks, outbox rows, idempotency records) leak into
    the next operation's generated cases and the suite's result depends on the
    run order.
    """
    global _caller
    _caller = ADMIN_CALLER
    _install_fakes()


def set_policy(
    decision: str | None = None,
    raises: Exception | None = None,
    on_call: Callable[[dict[str, Any], int], Any] | None = None,
) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the operation answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``on_call`` installs a per-call hook invoked with the
    recorded call and the 1-based call number before the decision is produced
    (it can count calls, raise or return a decision string).
    ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises
    if on_call is not None:
        _policy.on_call = on_call


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the scoping / machine legs)."""
    global _caller
    _caller = caller


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def order_client() -> _FakeOrderClient:
    """The fake product-order client (the consumer's read-back seam)."""
    assert _order_client is not None
    return _order_client


def party_client() -> _FakePartyClient:
    """The fake party-account resolution client."""
    assert _party_client is not None
    return _party_client


def dedupe_client() -> _FakeDynamoResource:
    """The fake event-dedupe DynamoDB resource."""
    assert _dedupe is not None
    return _dedupe


def s3() -> _FakeS3:
    """The fake S3 client (the report export's PutObject/presign seam and the
    document staging/final object seam)."""
    assert _s3 is not None
    return _s3


def ssm() -> _FakeSSM:
    """The fake SSM client (the upload-policy parameter seam)."""
    assert _ssm is not None
    return _ssm


def set_upload_policy(policy: dict[str, Any]) -> None:
    """Script the upload-policy parameter value and drop the cached reader
    (the design's cache-bypass hook — the 'configuration change takes effect'
    leg)."""
    assert _ssm is not None
    _ssm.policy = policy
    _upload_policy.reset_policy_reader()


def reset_upload_policy_reader() -> None:
    """Drop the cached policy reader (a test's scripted SSM failure must not
    leak into the next test)."""
    _upload_policy.reset_policy_reader()


def dsql() -> Any:
    """The current in-memory DSQL connection (outbox-row assertions)."""
    assert _conn is not None
    return _conn


def seed_rows(table: str, rows: list[dict[str, Any]]) -> None:
    """Add rows to the in-memory DSQL fake (e.g. an owner-less project or a
    seeded checklist instance a contract test needs before calling the API)."""
    assert _conn is not None
    _conn.seed(table, rows)


def seed_group_coverage(
    group_id: str,
    *,
    members: Iterable[str] = (),
    covered_customers: Iterable[str] = (),
) -> None:
    """Seed a user group's members and covered customers (add-user-groups).

    The project-management fake resolves the shared effective-coverage
    ``UNION ALL`` query (direct assignments ∪ group-covered customers) from
    the four ``identity_user_group*`` tables.
    """
    assert _conn is not None
    _conn.seed_user_group(group_id)
    for user_id in members:
        _conn.seed_user_group_member(group_id, user_id)
    for customer_key in covered_customers:
        _conn.seed_user_group_customer(group_id, customer_key)


def remove_group_member(group_id: str, user_id: str) -> None:
    """Remove one membership row (the revocation leg, add-user-groups)."""
    assert _conn is not None
    _conn.remove_user_group_member(group_id, user_id)


def seed_group(
    name: str = GROUP_G1_NAME,
    *,
    admins: Iterable[str] = (),
    members: Iterable[str] = (),
    covered_customers: Iterable[str] = (),
    group_id: uuid.UUID | str | None = None,
) -> uuid.UUID:
    """Seed one user group with its admins, members and covered customers.

    The two contract example groups already exist in the seed (their row is
    reused when the same id is passed); a new name/id creates a new group.
    Returns the group id.
    """
    assert _conn is not None
    gid = str(group_id or uuid.uuid4())
    existing = [
        row
        for row in _conn.tables.get("identity_user_group", [])
        if str(row.get("id")) == gid
    ]
    if not existing:
        _conn.seed_user_group(gid, name)
    for admin in admins:
        _conn.seed_user_group_admin(gid, admin)
    for member in members:
        _conn.seed_user_group_member(gid, member)
    for customer in covered_customers:
        _conn.seed_user_group_customer(gid, customer)
    return uuid.UUID(gid)


#: The role name → role-id map the directory fake's role check reads.
_ROLE_IDS = {
    "admin": "role-admin",
    "customerProjectManager": "role-pm",
    "programManager": "role-pgm",
    "internalReadOnly": "role-ro",
    "orderOperations": "role-ops",
}


def seed_directory_user(
    user_id: str,
    *,
    email: str | None = None,
    display_name: str | None = None,
    status: str = "active",
    roles: Iterable[str] = (),
    covers: Iterable[str] = (),
) -> None:
    """Add one directory user with its roles and direct customer assignments
    (the display-name precedence and eligibility legs)."""
    assert _conn is not None
    _conn.seed_identity_user(
        user_id, email=email, display_name=display_name, status=status
    )
    for role in roles:
        _conn.seed(
            "identity_user_role",
            [{"user_id": user_id, "role_id": _ROLE_IDS.get(role, f"role-{role}")}],
        )
    for customer in covers:
        _conn.seed(
            "identity_customer_assignment",
            [{"user_id": user_id, "customer_key": customer}],
        )


def seed_project(
    project_id: uuid.UUID | str | None = None,
    *,
    customer: str = CUSTOMER_A,
    name: str = "Seeded project",
    description: str | None = None,
    state: str = "active",
    owner_user_id: str | None = None,
    owner_group_id: uuid.UUID | str | None = None,
    execution_readiness: str = "pending",
) -> uuid.UUID:
    """Seed one customer project with an optional person or group owner (the
    one-owner invariant: at most one of the two is set)."""
    assert _conn is not None
    if owner_user_id is not None and owner_group_id is not None:
        raise ValueError("one owner only: owner_user_id xor owner_group_id")
    pid = str(project_id or uuid.uuid4())
    _conn.seed(
        "project_customer_project",
        [
            {
                "id": pid,
                "customer_external_id": customer,
                "name": name,
                "description": description,
                "state": state,
                "source": "orderFeed",
                "owner_user_id": owner_user_id,
                "owner_group_id": (
                    str(owner_group_id) if owner_group_id is not None else None
                ),
                "execution_readiness": execution_readiness,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    return uuid.UUID(pid)


def seed_group_project(
    group_id: uuid.UUID | str,
    *,
    project_id: uuid.UUID | str | None = None,
    customer: str = CUSTOMER_A,
    name: str = "Group queue project",
    state: str = "active",
) -> uuid.UUID:
    """Seed a project waiting in ``group_id``'s queue (``owner_group_id`` set,
    ``owner_user_id`` null) — the group queue read and group assignment legs."""
    return seed_project(
        project_id,
        customer=customer,
        name=name,
        state=state,
        owner_group_id=group_id,
    )


def table_rows(table: str) -> list[dict[str, Any]]:
    """A snapshot of the rows in one fake table (audit/outbox/acceptance
    assertions)."""
    assert _conn is not None
    return [dict(row) for row in _conn.tables.get(table, [])]


def outbox_rows() -> list[dict[str, Any]]:
    """The rows the outbox writer persisted (the transactional-event rows)."""
    return table_rows("project_outbox")


def audit_rows() -> list[dict[str, Any]]:
    """The identity audit-entry rows written by the handlers (TM-5)."""
    return table_rows("identity_audit_entry")


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the project-management table for
    the duration of the wrapped block and restore the previous value
    afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the project-management suite must not leak its
    table name into the other modules' runs (the CPQ-harness rule).
    """
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = IDEMPOTENCY_TABLE
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
        else:
            os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@contextlib.contextmanager
def caller_injection() -> Iterator[None]:
    """Make the project-management caller injection the active one for the
    block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a project-management test can run while another component's fake is
    active, and the injected principal would be wrong. This context manager
    re-applies the project-management injection for the wrapped block and
    restores the previous ``authenticate`` afterwards (the m-0200 lesson).
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    _inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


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
    from galaxy_common.tmf import TmfApiError as _TmfApiError
    from galaxy_common.tmf import TmfErrorKind as _TmfErrorKind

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
            raise _TmfApiError(_TmfErrorKind.AUTHENTICATION, reason="MissingToken")
        auth_module._current_caller.set(_caller)
        return _caller

    handler_module = sys.modules["galaxy_common.handler"]
    handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "project-management.yaml"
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
    body: Any  # parsed JSON (dict/list) or None when the body is empty

    @property
    def json(self) -> Any:
        return self.body


def call(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    ``path`` may carry a query string (``/customerProject?limit=2``).
    ``json_body`` is serialized to JSON; ``raw_body`` sends a literal body
    (for malformed-JSON cases). The default headers carry a bearer token (the
    harness injects the caller); pass ``headers={"Authorization": None}`` to
    send no bearer and exercise the 401 path.
    """
    import json as _json

    query = ""
    if "?" in path:
        path, _, query = path.partition("?")

    if raw_body is not None:
        payload = raw_body.encode("utf-8")
    elif json_body is not None:
        payload = _json.dumps(json_body).encode("utf-8")
    else:
        payload = b""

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

    # Invoke the router directly (the WSGI ``app`` path is what Schemathesis
    # drives; this helper returns the parsed result for the explicit shape
    # tests).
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
