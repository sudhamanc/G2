"""WSGI adapter that serves the party-account Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``party_account.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/party-account.yaml`` without AWS or a
running server (the ``product_ordering_wsgi.py`` pattern).

The harness runs a *healthy admin* configuration by default:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/wrong-
  audience tokens are unreachable here by design (the token content is not
  verified) — they are covered by the unit suites (see README.md).
  :func:`set_caller` switches the injected principal (the PM / order-operations
  / M2M callers for the scoping and machine-caller legs);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract test module scripts
  ``EXPLICIT_DENY`` (→ 403) and a raise (→ 503 fail closed) for the explicit
  shape tests. The **real-Cedar** verification of the deployed policy set
  (TM-PA-01/TM-PA-02) is ``tests/security/test_party_account_security.py``;
- DSQL is the service's in-memory fake
  (``services/party-account/tests/fakedb.py``, loaded under a unique module
  name so it cannot collide with the other harnesses' ``fakedb``), seeded
  with the demo projection (two customers — ``customer-a``/``customer-b``,
  aligned with the identity-access demo keys and the party simulator's seed
  per D7/ADR-0011 — one party role and one billing account per customer) and
  the PM→customer-a assignment;
- the source-of-truth client is a **scriptable** fake (``set_source``): the
  demo listings by default (the sync's pull stage), with a raises mode for
  the 503 ``SourceOfTruthUnavailable`` leg;
- the hub publisher is a fake that collects envelopes;
- the Secrets Manager seam is a sentinel fake (never reached — the publisher
  is faked, so the M2M token path is not exercised here; it is covered by
  ``services/party-account/tests/test_m2m.py`` and
  ``tests/security/test_party_account_security.py``);
- the idempotency table is a moto-backed DynamoDB created by the contract
  test module's module-scoped fixture (its own table name, isolated from the
  other harnesses'). ``IDEMPOTENCY_TABLE_NAME`` is deliberately NOT set at
  import (a shared global other modules read — the CPQ-harness rule); each
  test module sets/restores it around its own runs.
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
sys.path.insert(0, str(ROOT / "services" / "party-account" / "src"))

# Environment the handlers read at import — set BEFORE importing
# party_account.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-product-ordering-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-party-account-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-party-account-contract"
)
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "party-account" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "party_account_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module  # noqa: E402
from galaxy_common.auth import Caller  # noqa: E402
from galaxy_common.policy import IsAuthorizedResult  # noqa: E402

from party_account import deps, router  # noqa: E402

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the contract test module's moto fixture creates. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-pa-contract"

#: The verified admin caller every contract request runs as by default
#: (JWT is injected, not verified — see module docstring).
ADMIN_CALLER = Caller(
    kind="user", subject="admin-contract-sub", roles=("admin",)
)

#: A user holding only the customer-project-manager role (assigned to
#: ``customer-a`` only — the seeded ``identity_customer_assignment`` row).
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

#: A user holding only the order-operations role.
ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)

#: A user holding only the programManager role (add-user-groups task 8.1:
#: the PGM supervised-union coverage cases).
PGM_CALLER = Caller(kind="user", subject="pgm-contract-sub", roles=("programManager",))

#: A group-covered project manager: no direct assignment; the tests seed a
#: group membership and covered customers for it.
GROUP_PM_CALLER = Caller(
    kind="user", subject="pm-two-contract-sub", roles=("customerProjectManager",)
)

#: The product-ordering M2M client (the named-Client readPartyData permit —
#: TM-PA-01).
PRODUCT_ORDERING_M2M_CALLER = Caller(
    kind="client", subject="client-product-ordering-m2m", roles=()
)

#: ANY OTHER Client principal — the named-Client permit must NOT cover it
#: (TM-PA-01: never a blanket ``principal is Client`` grant).
OTHER_CLIENT_CALLER = Caller(kind="client", subject="client-someone-else-m2m", roles=())

# Fixed seed ids (stable across runs; the contract never asserts specific ids).
CUSTOMER_A_ID = uuid.UUID("c1a2b3d4-0000-4000-8000-000000000001")
CUSTOMER_B_ID = uuid.UUID("c1a2b3d4-0000-4000-8000-000000000002")
PARTY_ROLE_A_ID = uuid.UUID("b3c4d5e6-0000-4000-8000-000000000001")
PARTY_ROLE_B_ID = uuid.UUID("b3c4d5e6-0000-4000-8000-000000000002")
ACCOUNT_A_ID = uuid.UUID("a77b3d40-0000-4000-8000-000000000001")
ACCOUNT_B_ID = uuid.UUID("a77b3d40-0000-4000-8000-000000000002")
ASSIGNMENT_ID = uuid.UUID("9c4e8a1b-0000-4000-8000-000000000001")
SEED_TS = datetime(2026, 12, 6, 18, 0, 0, tzinfo=UTC)

#: The system-of-record identifier the projection stamps (source_client.py).
SYSTEM_OF_RECORD = "party-simulator"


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

    ``set_policy(decision=...)`` scripts an ``EXPLICIT_DENY`` (→ 403) and
    ``set_policy(raises=...)`` scripts an unavailable policy service (→ 503
    fail closed). The default is an explicit ALLOW for the admin caller.

    For a non-admin user caller the default ALLOW is replaced by a
    store-independent stand-in for the delivered ``readPartyData`` permits
    (add-user-groups task 8.2 coverage-basis cases): the collection permits
    admit ``customerProjectManager`` / ``programManager``; the per-item permit
    (``PartyRecord``) allows only when ``context.assignedCustomers`` contains
    ``context.targetCustomer``. Admins pass via ``adminFullAccess``. The
    real-Cedar verification stays in tests/security/test_party_account_security.py.
    """

    def __init__(self) -> None:
        self.decision = "ALLOW"
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def _evaluate_read_party_data(self, record: dict[str, Any]) -> str:
        principal = record.get("principal") or {}
        if principal.get("entityType") != "User":
            return "ALLOW"
        roles = _roles_of(record)
        if "admin" in roles:
            return "ALLOW"
        if not (
            "customerProjectManager" in roles or "programManager" in roles
        ):
            return "IMPLICIT_DENY"
        resource = (record.get("resource") or {}).get("entityType")
        if resource == "PartyRecord":
            target = ((record.get("context") or {}).get("targetCustomer") or {}).get(
                "string"
            )
            assigned = _cedar_set(record, "assignedCustomers")
            return "ALLOW" if target is not None and target in assigned else "IMPLICIT_DENY"
        return "ALLOW"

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
        if self.raises is not None:
            raise self.raises
        action_id = (action or {}).get("actionId")
        if self.decision == "ALLOW" and action_id == "readPartyData":
            return IsAuthorizedResult(decision=self._evaluate_read_party_data(record))
        return IsAuthorizedResult(decision=self.decision)


class _FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class _FakeSourceClient:
    """The source-of-truth pull client fake (design §3 seam).

    Serves the demo listings (the party simulator's seeded shape); the
    listings are **mutable** (a test renames a customer in the "source" and
    triggers a refresh). ``set_source(raises=...)`` scripts the source
    outage (the 503 ``SourceOfTruthUnavailable`` leg / the failed sync-run
    record).
    """

    def __init__(self) -> None:
        self.raises: Exception | None = None
        self.customers: list[dict[str, Any]] = [
            {
                "externalId": "customer-a",
                "name": "Acme Enterprises",
                "status": "active",
            },
            {
                "externalId": "customer-b",
                "name": "Globex Corporation",
                "status": "active",
            },
        ]
        self.party_roles: list[dict[str, Any]] = [
            {
                "externalId": "ext-party-3",
                "name": "Site Contact — Acme HQ",
                "role": "siteContact",
                "customerExternalId": "customer-a",
                "characteristics": {
                    "email": "contact@acme.example",
                    "phone": "+1-555-0100",
                },
                "status": "active",
            },
            {
                "externalId": "ext-party-8",
                "name": "Site Contact — Globex HQ",
                "role": "siteContact",
                "customerExternalId": "customer-b",
                "characteristics": {"email": "contact@globex.example"},
                "status": "active",
            },
        ]
        self.billing_accounts: list[dict[str, Any]] = [
            {
                "externalId": "ba-77",
                "name": "Acme Enterprises — Billing",
                "accountType": "billing",
                "state": "active",
                "customerExternalId": "customer-a",
            },
            {
                "externalId": "ba-88",
                "name": "Globex Corporation — Billing",
                "accountType": "billing",
                "state": "active",
                "customerExternalId": "customer-b",
            },
        ]

    def list_customers(self) -> list[dict[str, Any]]:
        return self._guard(self.customers)

    def list_party_roles(self) -> list[dict[str, Any]]:
        return self._guard(self.party_roles)

    def list_billing_accounts(self) -> list[dict[str, Any]]:
        return self._guard(self.billing_accounts)

    def _guard(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.raises is not None:
            raise self.raises
        return [dict(record) for record in records]


class _FakeSecrets:
    """Sentinel Secrets Manager client (never reached — the publisher is
    faked, so the M2M token path is not exercised here)."""


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_source: _FakeSourceClient | None = None
_caller: Caller = ADMIN_CALLER


class ContractDSQL(_fakedb.FakeDSQL):
    """FakeDSQL with the migrations' ``DEFAULT now()`` columns applied.

    The in-memory fake has no SQL column defaults; real DSQL fills
    ``last_synced_at``/``created_at``/``updated_at``/``started_at``
    (``NOT NULL DEFAULT now()`` — migrations 0001..0005). The harness applies
    them on insert so serialized resources carry the contract-required
    timestamps (the identity-access ``ContractDSQL`` precedent).
    """

    _DEFAULT_NOW: dict[str, tuple[str, ...]] = {
        "party_customer": ("last_synced_at", "created_at", "updated_at"),
        "party_role": ("last_synced_at", "created_at", "updated_at"),
        "party_account": ("last_synced_at", "created_at", "updated_at"),
        "party_interaction": ("created_at",),
        "party_sync_run": ("started_at",),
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


def _seed(conn: Any) -> None:
    """Seed the demo projection the handlers (and the contract examples) use.

    The customer external ids are ``customer-a``/``customer-b`` — aligned
    with the identity-access demo customer keys and the party simulator's
    seed (D7/ADR-0011: the customer's own external id is its PM-scoping
    key).
    """
    conn.seed(
        "party_customer",
        [
            {
                "id": CUSTOMER_A_ID,
                "external_id": "customer-a",
                "system_of_record": SYSTEM_OF_RECORD,
                "name": "Acme Enterprises",
                "description": "Enterprise customer — demo seed",
                "status": "active",
                "last_synced_at": SEED_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": CUSTOMER_B_ID,
                "external_id": "customer-b",
                "system_of_record": SYSTEM_OF_RECORD,
                "name": "Globex Corporation",
                "description": "Enterprise customer — demo seed",
                "status": "active",
                "last_synced_at": SEED_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "party_role",
        [
            {
                "id": PARTY_ROLE_A_ID,
                "external_id": "ext-party-3",
                "system_of_record": SYSTEM_OF_RECORD,
                "name": "Site Contact — Acme HQ",
                "role": "siteContact",
                "customer_external_id": "customer-a",
                "attributes": {
                    "email": "contact@acme.example",
                    "phone": "+1-555-0100",
                },
                "status": "active",
                "last_synced_at": SEED_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": PARTY_ROLE_B_ID,
                "external_id": "ext-party-8",
                "system_of_record": SYSTEM_OF_RECORD,
                "name": "Site Contact — Globex HQ",
                "role": "siteContact",
                "customer_external_id": "customer-b",
                "attributes": {"email": "contact@globex.example"},
                "status": "active",
                "last_synced_at": SEED_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "party_account",
        [
            {
                "id": ACCOUNT_A_ID,
                "external_id": "ba-77",
                "system_of_record": SYSTEM_OF_RECORD,
                "name": "Acme Enterprises — Billing",
                "account_type": "billing",
                "state": "active",
                "customer_external_id": "customer-a",
                "last_synced_at": SEED_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": ACCOUNT_B_ID,
                "external_id": "ba-88",
                "system_of_record": SYSTEM_OF_RECORD,
                "name": "Globex Corporation — Billing",
                "account_type": "billing",
                "state": "active",
                "customer_external_id": "customer-b",
                "last_synced_at": SEED_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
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


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher, source client and
    secrets into the seams."""
    global _conn, _policy, _publisher, _source, _caller
    _conn = ContractDSQL()
    _seed(_conn)
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _source = _FakeSourceClient()
    _caller = ADMIN_CALLER
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_source_client(_source)
    deps.set_secrets(_FakeSecrets())


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded DSQL, policy, publisher,
    source client) so every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    interactions, sync runs, outbox rows, idempotency records) leak into the
    next operation's generated cases and the suite's result depends on the
    run order.
    """
    _install_fakes()


def set_policy(decision: str | None = None, raises: Exception | None = None) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the operation answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises


def set_source(raises: Exception | None = None) -> None:
    """Script the source-of-truth fake (the outage leg).

    ``raises=<exception>`` → every listing raises it (the sync maps it to
    the failed sync-run record / the 503 ``SourceOfTruthUnavailable`` leg).
    ``reset_harness()`` restores the demo listings.
    """
    assert _source is not None
    _source.raises = raises


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the scoping / machine legs)."""
    global _caller
    _caller = caller


def seed_group_coverage(
    group_id: str,
    *,
    members: Iterable[str] = (),
    covered_customers: Iterable[str] = (),
) -> None:
    """Seed a user group's members and covered customers (effective coverage).

    The in-memory DSQL fake resolves the shared ``UNION ALL`` coverage query
    from the four ``identity_user_group*`` tables, so a seeded membership
    grants and a removed one revokes on the next request.
    """
    assert _conn is not None
    _conn.seed_group(group_id)
    for user_id in members:
        _conn.seed_group_membership(group_id, user_id)
    _conn.seed_group_customers(group_id, list(covered_customers))


def remove_group_member(group_id: str, user_id: str) -> None:
    """Remove one membership row (the revocation leg)."""
    assert _conn is not None
    _conn.tables["identity_user_group_member"] = [
        row
        for row in _conn.tables.get("identity_user_group_member", [])
        if not (
            str(row.get("group_id")) == str(group_id)
            and str(row.get("user_id")) == str(user_id)
        )
    ]


def seed_program_assignment(
    program_manager_user_id: str, project_manager_user_id: str
) -> None:
    """Seed an ``identity_program_assignment`` row (program-manager union)."""
    assert _conn is not None
    _conn.seed(
        "identity_program_assignment",
        [
            {
                "id": str(uuid.uuid4()),
                "program_manager_user_id": program_manager_user_id,
                "project_manager_user_id": project_manager_user_id,
                "assigned_at": SEED_TS,
            }
        ],
    )


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def source_client() -> _FakeSourceClient:
    """The mutable fake source client (rename/create-in-source legs)."""
    assert _source is not None
    return _source


def dsql() -> Any:
    """The current in-memory DSQL connection (outbox-row assertions)."""
    assert _conn is not None
    return _conn


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the party-account table for the
    duration of the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the party-account suite must not leak its table
    name into the other modules' runs (the CPQ-harness rule).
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
    """Make the party-account caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a party-account test can run while another component's fake (the
    identity/product-ordering/CPQ harnesses) is active, and the injected
    principal would be wrong. This context manager re-applies the
    party-account injection for the wrapped block and restores the previous
    ``authenticate`` afterwards, so the suite neither depends on import order
    nor leaks its fake into the other modules' runs (the m-0200 lesson; the
    CPQ-harness ``admin_caller()`` pattern).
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
_SPEC_PATH = ROOT / "contracts" / "openapi" / "party-account.yaml"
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

    ``path`` may carry a query string (``/customer?limit=2``).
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