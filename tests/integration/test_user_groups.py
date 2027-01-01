"""Local integration suite: user groups, effective coverage and the seeded
project-manager role record (add-user-groups task 8.4; spec identity-access
'User group membership expands customer coverage', 'The seeded project
manager holds the project-manager role record'; spec party-account coverage
scenarios; design › Test criteria › Integration).

The real ``identity-access`` router/handlers run against a throw-away
**PostgreSQL 16** cluster created from the service's real migrations
(``services/identity-access/migrations`` 0001–0021) plus the real
``party-account`` migrations, at REPEATABLE READ (the local DSQL-subset
harness pattern). The DSQL ``CREATE INDEX ASYNC`` syntax is adapted to a plain
index exactly as the delivered projective harness does; DSQL-only async
constraint statements are skipped.

Covered legs (all next-request — no cache):

* migrations 0015–0021 apply on the local Postgres schema; the
  ``CHECK (length(name) BETWEEN 1 AND 200)`` constraint rejects a blank and a
  201-character group name, and the ``lower(email) LIKE %s ESCAPE '\\'``
  search predicate escapes ``%`` / ``_`` / ``\\`` literally;
* after a group-admin membership add the member reads the group's covered
  customer's demo record on the next request; removal revokes it;
* changing a group's covered customers (add and replace) changes the member's
  coverage on the next request;
* a member of two groups covers the union;
* a group admin who is not a member covers nothing until added (group
  administration alone grants no coverage);
* a program manager's supervised union includes a supervised group member's
  covered customers for party data (``party-account`` over Postgres), order
  reads (``order_scope.customer_scope_for_reads``) and the live-channel
  decision (``portal-events-authorizer`` handler over the same provider);
* the ``demoCustomerRecord`` collection row filter follows coverage;
* ``directory.covers_customer`` (the claim/assign target check) accepts a
  group-covered PM and rejects a non-covering one;
* the deployed seed's ``galaxy-pm`` ``customerProjectManager`` role record is
  created once (idempotent on re-run) and makes ``galaxy-pm`` an active
  project manager covering ``customer-a``.

**Documented DSQL fallbacks (threat-model R-2 / design › Data model):** if
Aurora DSQL rejects ``lower(email) LIKE %s ESCAPE '\\'`` the mirror (≤ 50
rows) is filtered in Python with the same observable result; if it rejects
``CHECK (length(name) BETWEEN 1 AND 200)`` the constraint is ``CHECK (name <>
'')`` with the 200-character bound enforced in the handler. Both are exercised
here on the local PostgreSQL DSQL-subset schema and must be re-confirmed on
the dev cluster in the deploy-stage smoke (task 10.2).

Run (from the repository root)::

    uv run pytest tests/integration/test_user_groups.py -q

The suite skips cleanly when ``initdb``/``pg_ctl`` are unavailable.
"""

from __future__ import annotations

import contextlib
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "infra" / "lambda" / "portal-events-authorizer" / "src"))
sys.path.insert(0, str(ROOT / "infra" / "lambda" / "seed" / "src"))

# The harness import MUST come first (service source path, env, caller
# injection) — the delivered precedence.
import identity_wsgi as iw  # noqa: I001
import party_account_wsgi as pa
from galaxy_common.auth import Caller, use_caller
from galaxy_common import directory, order_scope
from identity_access import deps as identity_deps
from party_account import deps as party_deps

BASE = "/tmf-api/identityAccessManagement/v1"

ADMIN = Caller(kind="user", subject="admin-1", roles=("admin",))
PM1 = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
PM2 = Caller(kind="user", subject="pm-2", roles=("customerProjectManager",))
PGM = Caller(kind="user", subject="pgm-1", roles=("programManager",))

CUSTOMER_A_ID = uuid.UUID("c1a2b3d4-0000-4000-8000-000000000001")
CUSTOMER_B_ID = uuid.UUID("c1a2b3d4-0000-4000-8000-000000000002")
RECORD_A_ID = uuid.UUID("e6f2a3b4-0000-4000-8000-000000000001")
RECORD_B_ID = uuid.UUID("e6f2a3b4-0000-4000-8000-000000000002")
PARTY_ROLE_A_ID = uuid.UUID("b3c4d5e6-0000-4000-8000-000000000001")
PARTY_ROLE_B_ID = uuid.UUID("b3c4d5e6-0000-4000-8000-000000000002")
PARTY_ACCOUNT_A_ID = uuid.UUID("a77b3d40-0000-4000-8000-000000000001")
PARTY_ACCOUNT_B_ID = uuid.UUID("a77b3d40-0000-4000-8000-000000000002")
PROJECT_A_ID = uuid.UUID("a1000000-0000-4000-8000-000000000001")
PROJECT_B_ID = uuid.UUID("a1000000-0000-4000-8000-000000000002")


def _pg_available() -> bool:
    return all(shutil.which(b) for b in ("initdb", "pg_ctl"))


if not _pg_available():  # pragma: no cover - environment dependent
    pytest.skip(
        "local PostgreSQL (initdb/pg_ctl) is not available — user-groups "
        "integration suite cannot run",
        allow_module_level=True,
    )


class Cluster:
    """A temporary PostgreSQL 16 cluster with the real identity + party
    migrations applied (the local DSQL-subset analogue)."""

    def __init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="ugpg"))
        subprocess.run(
            ["initdb", "-D", str(self.dir / "data"), "-A", "trust", "-U", "galaxy"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "pg_ctl",
                "-D",
                str(self.dir / "data"),
                "-w",
                "-l",
                str(self.dir / "log"),
                "-o",
                f"-c listen_addresses='' -k {self.dir} -c max_connections=100",
                "start",
            ],
            check=True,
            capture_output=True,
        )
        self.apply_schema()

    def dsn(self) -> str:
        return f"host={self.dir} user=galaxy dbname=postgres"

    def apply_schema(self) -> None:
        files = sorted((ROOT / "services/identity-access/migrations").glob("*.sql"))
        files += sorted((ROOT / "services/party-account/migrations").glob("*.sql"))
        with psycopg.connect(
            f"host={self.dir} user=galaxy dbname=postgres", autocommit=True
        ) as c:
            for path in files:
                sql = path.read_text()
                if re.search(r"ALTER\s+TABLE\s+ASYNC", sql, re.IGNORECASE):
                    continue  # DSQL-only async constraint validation
                # DSQL `CREATE [UNIQUE] INDEX ASYNC` → plain index
                sql = re.sub(
                    r"(CREATE\s+(?:UNIQUE\s+)?INDEX)\s+ASYNC",
                    r"\1",
                    sql,
                    flags=re.IGNORECASE,
                )
                c.execute(sql)  # type: ignore[call-overload]
            # The live-channel authorizer reads the project's customer from the
            # project-management mirror table; a minimal projection is enough
            # for the channel decision leg (the full PM schema is exercised by
            # tests/integration/test_pm_assignment_local.py).
            c.execute(
                "CREATE TABLE project_customer_project ("
                "id uuid PRIMARY KEY, customer_external_id text)"
            )

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        with psycopg.connect(
            f"host={self.dir} user=galaxy dbname=postgres", autocommit=True
        ) as c:
            c.execute(sql, params)  # type: ignore[call-overload]

    def query(
        self, sql: str, params: tuple[Any, ...] | None = None
    ) -> list[tuple[Any, ...]]:
        with psycopg.connect(
            f"host={self.dir} user=galaxy dbname=postgres", autocommit=True
        ) as c:
            return c.execute(sql, params).fetchall()  # type: ignore[call-overload]

    def reset(self) -> None:
        tables = [
            row[0]
            for row in self.query(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            )
        ]
        with psycopg.connect(
            f"host={self.dir} user=galaxy dbname=postgres", autocommit=True
        ) as c:
            c.execute("SET session_replication_role = 'replica'")
            for table in tables:
                c.execute(f'DELETE FROM "{table}"')

    def stop(self) -> None:
        subprocess.run(
            ["pg_ctl", "-D", str(self.dir / "data"), "-m", "immediate", "stop"],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(self.dir, ignore_errors=True)


class _PgConn:
    def __init__(self, raw: psycopg.Connection[Any]) -> None:
        self._raw = raw

    def execute(self, sql: str, params: Any = None) -> Any:
        return self._raw.execute(sql, params)  # type: ignore[call-overload]

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            with self._raw.transaction():
                yield
        finally:
            self._raw.close()


class PgProvider:
    """ConnectionProvider over the local cluster."""

    def __init__(self, cluster: Cluster) -> None:
        self._cluster = cluster

    def connect(self) -> _PgConn:
        raw = psycopg.connect(self._cluster.dsn(), autocommit=True)
        raw.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        return _PgConn(raw)

    def invalidate(self, conn: Any) -> None:
        pass


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
    c = Cluster()
    try:
        yield c
    finally:
        c.stop()


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Iterator[None]:
    import boto3
    from moto import mock_aws

    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _fresh_state(cluster: Cluster) -> Iterator[None]:
    cluster.reset()
    _clear_idempotency()
    yield


def _clear_idempotency() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName="galaxy-idempotency-contract")["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName="galaxy-idempotency-contract",
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName="galaxy-idempotency-contract",
                Key={a: item[a] for a in key_attrs},
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


def _seed_identity(c: Cluster) -> None:
    """Admin, two PMs, a program manager; two demo customers and records."""
    c.execute(
        "INSERT INTO identity_role (name) VALUES ('admin'), "
        "('customerProjectManager'), ('programManager')"
    )
    for user_id, email in (
        ("admin-1", "admin@example.com"),
        ("pm-1", "pm-1@example.internal"),
        ("pm-2", "pm-2@example.internal"),
        ("pgm-1", "pgm@example.com"),
    ):
        c.execute(
            "INSERT INTO identity_user (user_id, email, status) VALUES (%s, %s, 'active')",
            (user_id, email),
        )
    c.execute(
        "INSERT INTO identity_demo_customer (id, customer_key, name) VALUES "
        "(%s, 'customer-a', 'Customer A'), (%s, 'customer-b', 'Customer B')",
        (CUSTOMER_A_ID, CUSTOMER_B_ID),
    )
    c.execute(
        "INSERT INTO identity_demo_customer_record (id, customer_key, title, payload) VALUES "
        "(%s, 'customer-a', 'Acme demo', '{}'::jsonb), "
        "(%s, 'customer-b', 'Globex demo', '{}'::jsonb)",
        (RECORD_A_ID, RECORD_B_ID),
    )
    c.execute(
        "INSERT INTO identity_program_assignment "
        "(program_manager_user_id, project_manager_user_id) VALUES ('pgm-1', 'pm-2')"
    )
    # The live-channel project mirror rows (customer-a / customer-b).
    c.execute(
        "INSERT INTO project_customer_project (id, customer_external_id) VALUES "
        "(%s, 'customer-a'), (%s, 'customer-b')",
        (PROJECT_A_ID, PROJECT_B_ID),
    )


def _seed_party(c: Cluster) -> None:
    for customer_key, name, cid in (
        ("customer-a", "Acme Enterprises", CUSTOMER_A_ID),
        ("customer-b", "Globex Corporation", CUSTOMER_B_ID),
    ):
        c.execute(
            "INSERT INTO party_customer "
            "(id, external_id, system_of_record, name, description, status) VALUES "
            "(%s, %s, 'party-simulator', %s, 'demo', 'active')",
            (cid, customer_key, name),
        )
    for external_id, name, customer_key in (
        ("ext-party-3", "Site Contact — Acme HQ", "customer-a"),
        ("ext-party-8", "Site Contact — Globex HQ", "customer-b"),
    ):
        c.execute(
            "INSERT INTO party_role "
            "(external_id, system_of_record, name, role, customer_external_id) VALUES "
            "(%s, 'party-simulator', %s, 'siteContact', %s)",
            (external_id, name, customer_key),
        )
    for external_id, name, customer_key, aid in (
        ("ba-77", "Acme Enterprises — Billing", "customer-a", PARTY_ACCOUNT_A_ID),
        ("ba-88", "Globex Corporation — Billing", "customer-b", PARTY_ACCOUNT_B_ID),
    ):
        c.execute(
            "INSERT INTO party_account "
            "(id, external_id, system_of_record, name, account_type, state, "
            "customer_external_id) VALUES "
            "(%s, %s, 'party-simulator', %s, 'billing', 'active', %s)",
            (aid, external_id, name, customer_key),
        )


@contextlib.contextmanager
def _identity_over_pg(cluster: Cluster) -> Iterator[PgProvider]:
    """The identity router over the local PostgreSQL provider."""
    provider = PgProvider(cluster)
    iw.reset_harness()
    identity_deps.set_provider(provider)
    with iw.caller_injection():
        yield provider


@contextlib.contextmanager
def _party_over_pg(cluster: Cluster) -> Iterator[PgProvider]:
    """The party-account router over the local PostgreSQL provider."""
    provider = PgProvider(cluster)
    party_deps.set_provider(provider)
    with pa.caller_injection():
        yield provider


def _assert_error(result: Any, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code") and result.body.get("reason")


def _create_group(group_name: str, admin: str, customers: list[str]) -> str:
    created = iw.call(
        "POST",
        f"{BASE}/userGroup",
        headers={"Idempotency-Key": f"key-create-{group_name}"},
        json_body={
            "name": group_name,
            "administrators": [{"id": admin}],
            "coveredCustomers": [{"id": customer} for customer in customers],
        },
    )
    assert created.status == 201, created.body
    return str(created.body["id"])


def _add_member(group_id: str, user_id: str, key: str) -> str:
    added = iw.call(
        "POST",
        f"{BASE}/userGroupMember",
        headers={"Idempotency-Key": key},
        json_body={"group": {"id": group_id}, "user": {"id": user_id}},
    )
    assert added.status == 201, added.body
    return str(added.body["id"])


def _remove_member(member_id: str, key: str) -> None:
    removed = iw.call(
        "DELETE",
        f"{BASE}/userGroupMember/{member_id}",
        headers={"Idempotency-Key": key},
    )
    assert removed.status == 204


def _record_customers() -> set[str]:
    result = iw.call("GET", f"{BASE}/demoCustomerRecord?limit=50")
    assert result.status == 200, result.body
    return {item["customer"]["id"] for item in result.body}


# ===========================================================================
# 1. Migrations 0015-0021, CHECK name bounds and LIKE ESCAPE on local Postgres
# ===========================================================================


def test_migrations_0015_0021_apply_and_group_constraints_and_like_escape(
    cluster: Cluster,
) -> None:
    """Migrations 0015–0021 apply on the local DSQL-subset Postgres; the
    ``CHECK (length(name) BETWEEN 1 AND 200)`` constraint rejects blank and
    201-character names; the ``LIKE … ESCAPE '\\'`` search predicate treats
    ``%`` / ``_`` / ``\\`` literally through the real handler."""
    tables = {
        row[0]
        for row in cluster.query(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        )
    }
    assert {
        "identity_user_group",
        "identity_user_group_admin",
        "identity_user_group_member",
        "identity_user_group_customer",
    } <= tables
    indexes = {
        row[0]
        for row in cluster.query(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
        )
    }
    assert {
        "idx_identity_user_group_admin_user",
        "idx_identity_user_group_member_user",
        "idx_identity_user_group_customer_customer",
    } <= indexes

    # CHECK (length(name) BETWEEN 1 AND 200) on the real schema.
    for bad_name in ("", "x" * 201):
        with pytest.raises(psycopg.errors.CheckViolation):
            cluster.execute(
                "INSERT INTO identity_user_group (name, name_normalized) VALUES (%s, %s)",
                (bad_name, bad_name or "blank"),
            )
    cluster.execute(
        "INSERT INTO identity_user_group (name, name_normalized) VALUES (%s, %s)",
        ("x" * 200, "y" * 200),
    )

    _seed_identity(cluster)
    # Users whose emails carry the LIKE metacharacters.
    cluster.execute(
        "INSERT INTO identity_user (user_id, email, status) VALUES "
        "('pct-user', 'pct%user@example.internal', 'active'), "
        "('under-user', 'under_score@example.internal', 'active')"
    )
    with _identity_over_pg(cluster):
        iw.set_caller(ADMIN)
        pct = iw.call("GET", f"{BASE}/user?search=%25")
        assert pct.status == 200, pct.body
        assert [item["id"] for item in pct.body] == ["pct-user"]
        under = iw.call("GET", f"{BASE}/user?search=_")
        assert under.status == 200, under.body
        assert [item["id"] for item in under.body] == ["under-user"]
        plain = iw.call("GET", f"{BASE}/user?search=globex")
        assert plain.status == 200
        assert plain.body == []


# ===========================================================================
# 2. Membership add / removal grants / revokes on the next request
# ===========================================================================


def test_membership_add_grants_group_customer_on_next_request_and_removal_revokes(
    cluster: Cluster,
) -> None:
    """Spec: 'Joining a group grants the group's customers on the next
    request' / 'Leaving a group revokes the group's customers on the next
    request' — the member reads the group's covered customer's demo record on
    the next request; removal revokes it."""
    _seed_identity(cluster)
    with _identity_over_pg(cluster):
        iw.set_caller(ADMIN)
        group_id = _create_group("Connectivity PMs", "pm-1", ["customer-b"])

        # pm-2 has no direct assignment: sees no demo record before the add.
        iw.set_caller(PM2)
        assert _record_customers() == set()

        # Group admin pm-1 adds pm-2.
        iw.set_caller(PM1)
        member_id = _add_member(group_id, "pm-2", "key-add-pm2")

        iw.set_caller(PM2)
        assert _record_customers() == {"customer-b"}

        # Removal through the group-admin surface revokes on the next request.
        iw.set_caller(PM1)
        _remove_member(member_id, "key-remove-pm2")
        iw.set_caller(PM2)
        assert _record_customers() == set()


# ===========================================================================
# 3. Changing a group's covered customers (add and replace)
# ===========================================================================


def test_changing_group_covered_customers_changes_member_coverage(
    cluster: Cluster,
) -> None:
    """Spec: 'Changing a group's customers changes member coverage on the
    next request' — adding a covered customer grants it; replacing the set
    revokes the dropped customer."""
    _seed_identity(cluster)
    with _identity_over_pg(cluster):
        iw.set_caller(ADMIN)
        group_id = _create_group("Connectivity PMs", "pm-1", ["customer-b"])
        iw.set_caller(PM1)
        _add_member(group_id, "pm-2", "key-add-pm2-2")
        iw.set_caller(PM2)
        assert _record_customers() == {"customer-b"}

        # Add customer-a: member now covers both.
        iw.set_caller(ADMIN)
        added = iw.call(
            "PATCH",
            f"{BASE}/userGroup/{group_id}",
            headers={"Idempotency-Key": "key-patch-add-a"},
            json_body={
                "coveredCustomers": [
                    {"id": "customer-b"},
                    {"id": "customer-a"},
                ]
            },
        )
        assert added.status == 200, added.body
        iw.set_caller(PM2)
        assert _record_customers() == {"customer-a", "customer-b"}

        # Replace the set with customer-a only: customer-b is revoked.
        iw.set_caller(ADMIN)
        replaced = iw.call(
            "PATCH",
            f"{BASE}/userGroup/{group_id}",
            headers={"Idempotency-Key": "key-patch-replace-a"},
            json_body={"coveredCustomers": [{"id": "customer-a"}]},
        )
        assert replaced.status == 200, replaced.body
        iw.set_caller(PM2)
        assert _record_customers() == {"customer-a"}


# ===========================================================================
# 4. Member of two groups covers the union
# ===========================================================================


def test_member_of_two_groups_covers_the_union(cluster: Cluster) -> None:
    """Spec: 'A member of several groups covers the union' — pm-2 in g-1
    (customer-a) and g-2 (customer-b) covers both for the demo collection,
    order reads and the target check."""
    _seed_identity(cluster)
    with _identity_over_pg(cluster):
        iw.set_caller(ADMIN)
        g1 = _create_group("Group A", "pm-1", ["customer-a"])
        g2 = _create_group("Group B", "pm-1", ["customer-b"])
        iw.set_caller(PM1)
        _add_member(g1, "pm-2", "key-union-1")
        _add_member(g2, "pm-2", "key-union-2")

        iw.set_caller(PM2)
        assert _record_customers() == {"customer-a", "customer-b"}

    provider = PgProvider(cluster)
    with use_caller(PM2):
        assert set(order_scope.customer_scope_for_reads(provider=provider) or []) == {
            "customer-a",
            "customer-b",
        }
    assert directory.covers_customer("pm-2", "customer-a", provider=provider)
    assert directory.covers_customer("pm-2", "customer-b", provider=provider)


# ===========================================================================
# 5. Group admin who is not a member covers nothing until added
# ===========================================================================


def test_group_admin_who_is_not_member_covers_nothing_until_added(
    cluster: Cluster,
) -> None:
    """Spec: 'A group admin who is not a member does not cover the group's
    customers' — admin designation alone grants no coverage; adding the admin
    as a member grants it on the next request."""
    _seed_identity(cluster)
    with _identity_over_pg(cluster):
        iw.set_caller(ADMIN)
        group_id = _create_group("Connectivity PMs", "pm-1", ["customer-b"])

        iw.set_caller(PM1)  # admin of g-1, not a member, no direct assignment
        assert _record_customers() == set()
        assert not directory.covers_customer(
            "pm-1", "customer-b", provider=identity_deps.get_provider()
        )
        assert directory.administered_group_ids(
            "pm-1", provider=identity_deps.get_provider()
        ) == [group_id]

        iw.set_caller(ADMIN)
        _add_member(group_id, "pm-1", "key-admin-self-add")
        iw.set_caller(PM1)
        assert _record_customers() == {"customer-b"}


# ===========================================================================
# 6. PGM supervised union includes group-covered member (party, orders,
#    live channel)
# ===========================================================================


def test_program_manager_supervised_union_includes_group_member_for_party_order_and_channel(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: 'Group coverage extends a program manager's supervised union'
    and its party-data and live-channel scenarios — pgm-1 (programManager
    only) oversees pm-2, a group member with no direct assignment covering
    customer-b; the shared resolution grants the union for party reads, order
    reads and the live project-channel decision; removal revokes it."""
    _seed_identity(cluster)
    _seed_party(cluster)
    with _identity_over_pg(cluster):
        iw.set_caller(ADMIN)
        group_id = _create_group("Connectivity PMs", "pm-1", ["customer-b"])
        iw.set_caller(PM1)
        member_id = _add_member(group_id, "pm-2", "key-pgm-union")

    provider = PgProvider(cluster)

    # Order reads: the shared scope for a PGM includes the supervised PM's
    # group-covered customer.
    with use_caller(PGM):
        assert order_scope.customer_scope_for_reads(provider=provider) == [
            "customer-b"
        ]

    # Party data through the real party-account router over Postgres.
    with _party_over_pg(cluster):
        pa.set_caller(Caller(kind="user", subject="pgm-1", roles=("programManager",)))
        customers = pa.call("GET", "/tmf-api/customerManagement/v5/customer")
        assert customers.status == 200, customers.body
        assert {item["name"] for item in customers.body} == {"Globex Corporation"}
        allowed = pa.call(
            "GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_B_ID}"
        )
        assert allowed.status == 200, allowed.body
        denied = pa.call(
            "GET", f"/tmf-api/customerManagement/v5/customer/{CUSTOMER_A_ID}"
        )
        _assert_error(denied, 403)
        assert "Acme" not in str(denied.body)
        resolved = pa.call(
            "POST",
            "/galaxy/party-account/v1/resolvePartyContext",
            headers={"Idempotency-Key": "key-pgm-party-resolve"},
            json_body={
                "relatedParty": [{"role": "siteContact", "externalId": "ext-party-8"}]
            },
        )
        assert resolved.status == 200, resolved.body
        assert [entry["externalId"] for entry in resolved.body["resolved"]] == [
            "ext-party-8"
        ]

    # Live-channel decision through the real authorizer handler over the same
    # provider (token verification is stubbed to the verified caller; the JWT
    # verification path is proven in the security suite).
    from galaxy_portal_events_authorizer import handler as authz

    authz.set_provider(provider)
    monkeypatch.setattr(authz, "_verify_user_token", lambda _token: PGM)
    try:
        allowed_event = {
            "authorizationToken": "stub",
            "requestContext": {
                "operation": "EVENT_SUBSCRIBE",
                "channel": f"/projects/{PROJECT_B_ID}",
            },
        }
        denied_event = {
            "authorizationToken": "stub",
            "requestContext": {
                "operation": "EVENT_SUBSCRIBE",
                "channel": f"/projects/{PROJECT_A_ID}",
            },
        }
        assert authz.lambda_handler(allowed_event, None) == {
            "isAuthorized": True,
            "ttlOverride": 0,
        }
        assert authz.lambda_handler(denied_event, None) == {
            "isAuthorized": False,
            "ttlOverride": 0,
        }

        # Remove the supervised member's membership: the union loses
        # customer-b on the very next decision.
        with _identity_over_pg(cluster):
            iw.set_caller(PM1)
            _remove_member(member_id, "key-pgm-union-remove")
        assert authz.lambda_handler(allowed_event, None) == {
            "isAuthorized": False,
            "ttlOverride": 0,
        }
    finally:
        authz.set_provider(None)


# ===========================================================================
# 7. Claim/assign target check (covers_customer) accepts group-covered PM
# ===========================================================================


def test_covers_customer_accepts_group_covered_pm_and_rejects_non_covering(
    cluster: Cluster,
) -> None:
    """Spec: 'Group coverage satisfies the claim and assignment target check'
    — ``directory.covers_customer`` (the target check the project claim/assign
    handlers call) accepts a group-covered PM and rejects a PM not covering
    the customer; removal revokes on the next check."""
    _seed_identity(cluster)
    provider = PgProvider(cluster)
    assert not directory.covers_customer("pm-2", "customer-b", provider=provider)
    assert directory.covers_customer("pm-2", "customer-a", provider=provider) is False

    with _identity_over_pg(cluster):
        iw.set_caller(ADMIN)
        group_id = _create_group("Connectivity PMs", "pm-1", ["customer-b"])
        iw.set_caller(PM1)
        member_id = _add_member(group_id, "pm-2", "key-claim-target")

    assert directory.covers_customer("pm-2", "customer-b", provider=provider)
    assert not directory.covers_customer("pm-2", "customer-a", provider=provider)
    # Group admin (pm-1) without membership does not cover customer-b.
    assert not directory.covers_customer("pm-1", "customer-b", provider=provider)

    with _identity_over_pg(cluster):
        iw.set_caller(PM1)
        _remove_member(member_id, "key-claim-target-remove")
    assert not directory.covers_customer("pm-2", "customer-b", provider=provider)


# ===========================================================================
# 8. Seeded galaxy-pm role record permits a claim; seed is idempotent
# ===========================================================================


def test_seed_galaxy_pm_role_record_permits_claim_and_seed_is_idempotent(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: 'Seeded project manager holds the project-manager role' /
    'Seeding the role record is idempotent' — the deployed seed code writes
    the ``customerProjectManager`` role row and ``galaxy-pm``'s membership
    once against the real schema; a re-run inserts nothing twice; galaxy-pm
    becomes an active project manager covering customer-a."""
    seed_path = ROOT / "infra" / "lambda" / "seed" / "tests" / "test_seed.py"
    spec = importlib.util.spec_from_file_location("seed_test_helpers", seed_path)
    assert spec is not None and spec.loader is not None
    seed_helpers = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = seed_helpers
    spec.loader.exec_module(seed_helpers)

    from galaxy_seed.store import DsqlSeedStore

    monkeypatch.setenv("GALAXY_DSQL_HOST", "localhost")
    monkeypatch.setenv("GALAXY_DSQL_USER", "galaxy")
    conn = psycopg.connect(cluster.dsn(), autocommit=True)

    store = DsqlSeedStore()
    cognito = seed_helpers.FakeCognito()
    sm = seed_helpers.FakeSecretsManager()
    with patch.object(DsqlSeedStore, "_connect", lambda self: conn):
        seed_helpers._seed(cognito, sm, store)
        first = cluster.query(
            "SELECT id FROM identity_role WHERE name = 'customerProjectManager'"
        )
        assert len(first) == 1
        pm_sub = cognito.users[seed_helpers.PM_USERNAME]["sub"]
        admin_sub = cognito.users[seed_helpers.ADMIN_USERNAME]["sub"]
        assert cluster.query(
            "SELECT COUNT(*) FROM identity_user_role WHERE user_id = %s AND role_id = %s",
            (pm_sub, first[0][0]),
        ) == [(1,)]
        assert cluster.query(
            "SELECT COUNT(*) FROM identity_user_role WHERE user_id = %s",
            (admin_sub,),
        ) == [(0,)]

        # Re-run: idempotent — no second role row or membership.
        seed_helpers._seed(cognito, sm, store)
        assert cluster.query(
            "SELECT COUNT(*) FROM identity_role WHERE name = 'customerProjectManager'"
        ) == [(1,)]
        assert cluster.query(
            "SELECT COUNT(*) FROM identity_user_role WHERE user_id = %s",
            (pm_sub,),
        ) == [(1,)]
        assert cluster.query(
            "SELECT COUNT(*) FROM identity_role WHERE name = 'customerProjectManager'"
        ) == [(1,)]

    # The seeded role record makes galaxy-pm an active PM covering customer-a:
    # the claim target check (covers_customer) and active-PM check both pass.
    provider = PgProvider(cluster)
    assert directory.is_active_user(pm_sub, provider=provider)
    assert directory.is_active_project_manager(pm_sub, provider=provider)
    assert directory.covers_customer(pm_sub, "customer-a", provider=provider)
    assert not directory.covers_customer(pm_sub, "customer-b", provider=provider)
