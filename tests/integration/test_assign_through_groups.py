"""Local integration suite: project assignment through user groups (task 9.2).

The real ``project_management`` router/handlers run against a throw-away
**PostgreSQL 16** cluster created from the services' real migrations (the
``tests/integration/test_pm_assignment_local.py`` harness pattern), so the
assign-projects-through-user-groups migrations ``0160``–``0169`` (the nullable
``owner_group_id``, the one-owner CHECK, the group queue and unassigned v2
indexes, the history group columns, the rule target-group column and the
exactly-one-target CHECK) and identity-access ``0022`` (``identity_user.
display_name``) are exercised by the same SQL the handlers run.

Every leg is sequential (no concurrent live calls; no order is submitted):

- a platform admin assigns an unassigned project to a group and it moves from
  the shared unassigned queue to that group's queue;
- a member claims from the group queue and the project leaves the queue with
  ``owner_group_id`` cleared;
- a non-member covering PM's claim is refused 403 and the project still waits
  in the group queue (ISS-1 / ADV-1 / ADV-7);
- a group admin assigns a member who then sees the project in ``myFollowUps``;
- a group-owned project is absent from every user's follow-ups view while the
  delivered customer-scoped collection still lists it with the group as owner
  and ``ownerDisplayName`` = the group name (ADV-5);
- a task created on a group-owned project has no owner;
- a rule targeting a group assigns at creation; a rule whose group was deleted
  leaves the project unassigned while creation still succeeds;
- display names on every owner-reporting read (recorded name, email,
  ``pm-noemail`` identifier, group name);
- the deletion guard end-to-end against the identity-access WSGI harness's
  scriptable project-management double (200 empty → 204, non-empty → 409
  naming the project, 503 → nothing deleted and the key reusable), with the
  SSM base-URL shape validated (ADV-3).

The suite skips cleanly when ``initdb``/``pg_ctl`` are unavailable. It never
runs ``tests/integration/test_project_management_dev.py``.

Run (from the repository root)::

    uv run pytest tests/integration/test_assign_through_groups.py -q
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first: it inserts the service source path and
# sets the env the handlers read at import (the delivered pattern).
from project_management_wsgi import (  # noqa: I001
    IDEMPOTENCY_TABLE,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    published_envelopes,
    reset_harness,
    set_caller,
)
from identity_wsgi import (  # noqa: I001
    PM_GUARD_MALFORMED_VALUES,
    PM_GUARD_POLICY_CONFIGURATION_MESSAGE,
    PM_GUARD_UNREACHABLE_MESSAGE,
    PM_GUARD_VALID_BASE,
    call as identity_call,
    caller_injection as identity_caller_injection,
    pm_guard_requests,
    reset_harness as identity_reset_harness,
    seed_group as identity_seed_group,
    set_pm_endpoint_parameter,
    set_pm_guard_empty,
    set_pm_guard_projects,
    set_pm_guard_status,
    table_rows as identity_table_rows,
)
from galaxy_common.auth import Caller
from project_management import deps

BASE = "/tmf-api/projectManagement/v5"
CUSTOMER_PROJECTS = f"{BASE}/customerProject"
PROJECT_TASKS = f"{BASE}/projectTask"
UNASSIGNED_QUEUE = f"{BASE}/unassignedQueue"
GROUP_QUEUE = f"{BASE}/groupQueue"
FOLLOW_UPS = f"{BASE}/myFollowUps"
OVERDUE = f"{BASE}/overdueTask"

IDEM_TABLE = IDEMPOTENCY_TABLE
IDENTITY_IDEM_TABLE = "galaxy-idempotency-contract"

#: The identity-access group-deletion guard fixtures (task 8.1). The identity
#: WSGI harness configures a healthy default (200, X-Total-Count 0) so the
#: delivered 204 delete tests stay exact.
G1_ID = "5f5b1f42-0000-4000-8000-000000000101"
G2_ID = "5f5b1f42-0000-4000-8000-000000000102"
G1_NAME = "Connectivity PMs"
G2_NAME = "Field Services"

ADMIN = Caller(kind="user", subject="admin-1", roles=("admin",))
PM1 = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
PM2 = Caller(kind="user", subject="pm-2", roles=("customerProjectManager",))
GADMIN = Caller(
    kind="user", subject="group-admin-1", roles=("customerProjectManager",)
)
RO = Caller(kind="user", subject="ro-1", roles=("internalReadOnly",))

_PROJECT_MANAGER_ROLE_ID = "00000000-0000-4000-8000-000000000002"
_ADMIN_ROLE_ID = "00000000-0000-4000-8000-000000000001"
_PGM_ROLE_ID = "00000000-0000-4000-8000-000000000003"
_RO_ROLE_ID = "00000000-0000-4000-8000-000000000004"

# Scope the fake AWS credentials the harness sets to this module (the
# ``test_pm_assignment_local.py`` precedent — do not leak them into a
# combined run with the cloud suites).
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


def _pg_available() -> bool:
    return all(shutil.which(b) for b in ("initdb", "pg_ctl"))


if not _pg_available():  # pragma: no cover - environment dependent
    pytest.skip(
        "local PostgreSQL (initdb/pg_ctl) is not available — the local "
        "assign-through-groups integration suite cannot run",
        allow_module_level=True,
    )


# ===========================================================================
# The local PostgreSQL cluster (real migrations; fresh database per test)
# ===========================================================================


class Cluster:
    """A temporary PostgreSQL cluster (unix socket only, trust auth)."""

    def __init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="atg_pg"))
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
        files += sorted((ROOT / "services/project-management/migrations").glob("*.sql"))
        files += sorted((ROOT / "services/project-management/outbox").glob("*.sql"))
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
            # FK constraints would force an ordering; disable check triggers for
            # the throw-away cluster's clean slate (local superuser only).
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


# ---------------------------------------------------------------------------
# Connection provider over the local cluster
# ---------------------------------------------------------------------------


class _Conn:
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
    """Connection provider over the local cluster at REPEATABLE READ."""

    def __init__(self, cluster: Cluster) -> None:
        self._cluster = cluster

    def connect(self) -> _Conn:
        raw = psycopg.connect(self._cluster.dsn(), autocommit=True)
        raw.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        return _Conn(raw)


# ===========================================================================
# Fixtures
# ===========================================================================


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
    c = Cluster()
    try:
        yield c
    finally:
        c.stop()


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Iterator[None]:
    yield
    for _k in _AWS_ENV_KEYS:
        if os.environ.get(_k) == "testing":
            os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Iterator[None]:
    """Moto-backed DynamoDB tables for the project-management and identity-access
    idempotency stores (both harnesses drive the shared gateway)."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        for table in (IDEM_TABLE, IDENTITY_IDEM_TABLE):
            client.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        yield


def _clear_idempotency() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    for table in (IDEM_TABLE, IDENTITY_IDEM_TABLE):
        desc = client.describe_table(TableName=table)["Table"]
        key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
        start_key: dict | None = None
        while True:
            resp = client.scan(
                TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
            )
            for item in resp.get("Items", []):
                client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
            start_key = resp.get("LastEvaluatedKey")
            if not start_key:
                break


@contextlib.contextmanager
def _pm_harness(cluster: Cluster) -> Iterator[None]:
    """A fresh project-management harness whose DSQL provider is the local
    PostgreSQL cluster (real migrations)."""
    with idempotency_table_env(), caller_injection():
        reset_harness()
        _clear_idempotency()
        deps.set_provider(PgProvider(cluster))
        yield


@pytest.fixture(autouse=True)
def _fresh_state(cluster: Cluster) -> Iterator[None]:
    cluster.reset()
    with _pm_harness(cluster):
        yield


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def _assert_error(result: Any, status: int, reason: str) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code") and result.body.get("reason")
    assert result.body["reason"] == reason
    assert result.headers.get("x-correlation-id")


# ===========================================================================
# SQL seed helpers (real tables)
# ===========================================================================


def _seed_directory(cluster: Cluster) -> None:
    """Roles, the two demo customers, users (with display-name precedence),
    their roles/assignments and group "Connectivity PMs".

    - ``pm-1``: active PM covering c-1 directly — NOT a member of g-1 (the
      non-member covering PM);
    - ``pm-2``: active PM with no direct assignment — a member of g-1 (covers
      c-1 through the group);
    - ``group-admin-1``: active PM administering g-1, not a member;
    - ``pm-name`` (recorded name "Ann"), ``pm-email`` (email only),
      ``pm-noemail`` (neither) — the display-name precedence fixtures;
    - ``u-9`` deactivated; ``ops-1`` orderOperations; ``ro-1`` read-only.
    """
    cluster.execute(
        "INSERT INTO identity_role (id, name) VALUES "
        "(%s, 'admin'), (%s, 'customerProjectManager'), "
        "(%s, 'programManager'), (%s, 'internalReadOnly'), "
        "('00000000-0000-4000-8000-000000000005', 'orderOperations')",
        (_ADMIN_ROLE_ID, _PROJECT_MANAGER_ROLE_ID, _PGM_ROLE_ID, _RO_ROLE_ID),
    )
    cluster.execute(
        "INSERT INTO identity_demo_customer (customer_key, name) VALUES "
        "('c-1', 'Customer One'), ('c-2', 'Customer Two')"
    )
    users = [
        ("admin-1", "admin@example.com", None, "active"),
        ("pm-1", "pm-1@example.com", None, "active"),
        ("pm-2", "pm-2@example.com", None, "active"),
        ("group-admin-1", "group-admin@example.com", None, "active"),
        ("pm-name", "recorded@example.com", "Ann", "active"),
        ("pm-email", "pm-email@example.com", None, "active"),
        ("pm-noemail", None, None, "active"),
        ("u-9", "u-9@example.com", None, "disabled"),
        ("ops-1", "ops-1@example.com", None, "active"),
        ("ro-1", "ro-1@example.com", None, "active"),
    ]
    for user_id, email, display_name, status in users:
        cluster.execute(
            "INSERT INTO identity_user (user_id, email, display_name, status) "
            "VALUES (%s, %s, %s, %s)",
            (user_id, email, display_name, status),
        )
    cluster.execute(
        "INSERT INTO identity_user_role (user_id, role_id) VALUES "
        "('admin-1', %s), ('pm-1', %s), ('pm-2', %s), ('group-admin-1', %s), "
        "('pm-name', %s), ('pm-email', %s), ('pm-noemail', %s), ('u-9', %s), "
        "('ops-1', '00000000-0000-4000-8000-000000000005'), ('ro-1', %s)",
        (
            _ADMIN_ROLE_ID,
            _PROJECT_MANAGER_ROLE_ID,
            _PROJECT_MANAGER_ROLE_ID,
            _PROJECT_MANAGER_ROLE_ID,
            _PROJECT_MANAGER_ROLE_ID,
            _PROJECT_MANAGER_ROLE_ID,
            _PROJECT_MANAGER_ROLE_ID,
            _PROJECT_MANAGER_ROLE_ID,
            _RO_ROLE_ID,
        ),
    )
    cluster.execute(
        "INSERT INTO identity_customer_assignment (user_id, customer_key) VALUES "
        "('pm-1', 'c-1'), ('pm-name', 'c-1'), ('pm-email', 'c-1'), "
        "('pm-noemail', 'c-1')"
    )
    cluster.execute(
        "INSERT INTO identity_user_group (id, name, name_normalized) VALUES "
        "(%s, %s, %s), (%s, %s, %s)",
        (G1_ID, G1_NAME, G1_NAME.casefold(), G2_ID, G2_NAME, G2_NAME.casefold()),
    )
    cluster.execute(
        "INSERT INTO identity_user_group_admin (group_id, user_id) VALUES (%s, 'group-admin-1')",
        (G1_ID,),
    )
    cluster.execute(
        "INSERT INTO identity_user_group_member (group_id, user_id) VALUES (%s, 'pm-2')",
        (G1_ID,),
    )
    cluster.execute(
        "INSERT INTO identity_user_group_customer (group_id, customer_key) VALUES (%s, 'c-1')",
        (G1_ID,),
    )


def _insert_project(
    cluster: Cluster,
    project_id: str,
    *,
    customer: str = "c-1",
    owner_user_id: str | None = None,
    owner_group_id: str | None = None,
    state: str = "active",
    name: str = "Acme enterprise rollout",
) -> None:
    assert owner_user_id is None or owner_group_id is None, "one owner only"
    cluster.execute(
        "INSERT INTO project_customer_project "
        "(id, customer_external_id, name, description, state, source, "
        "owner_user_id, owner_group_id, execution_readiness) VALUES "
        "(%s, %s, %s, %s, %s, 'manual', %s, %s, 'pending')",
        (project_id, customer, name, None, state, owner_user_id, owner_group_id),
    )


def _insert_task(
    cluster: Cluster,
    task_id: str,
    project_id: str,
    *,
    owner: str | None,
    status: str = "open",
    title: str = "Task",
    due_date: str | None = None,
) -> None:
    cluster.execute(
        "INSERT INTO project_task "
        "(id, customer_project_id, title, owner, status, due_date, transitions, "
        "created_by) VALUES (%s, %s, %s, %s, %s, %s, '[]'::jsonb, 'admin-1')",
        (task_id, project_id, title, owner, status, due_date),
    )


def _insert_rule(
    cluster: Cluster,
    *,
    priority: int = 1,
    customer: str = "c-1",
    target_user_id: str | None = None,
    target_group_id: str | None = None,
) -> str:
    assert (target_user_id is None) != (target_group_id is None), "exactly one target"
    rule_id = str(uuid.uuid4())
    cluster.execute(
        "INSERT INTO project_assignment_rule "
        "(id, priority, customer_external_id, target_user_id, target_group_id, active) "
        "VALUES (%s, %s, %s, %s, %s, true)",
        (rule_id, priority, customer, target_user_id, target_group_id),
    )
    return rule_id


def _project_owner(cluster: Cluster, project_id: str) -> tuple[Any, Any]:
    rows = cluster.query(
        "SELECT owner_user_id, owner_group_id FROM project_customer_project WHERE id = %s",
        (project_id,),
    )
    assert rows, f"project {project_id} not found"
    return rows[0][0], rows[0][1]


def _history(cluster: Cluster, project_id: str) -> list[tuple[Any, ...]]:
    return cluster.query(
        "SELECT mode, previous_owner_user_id, previous_owner_group_id, "
        "owner_user_id, owner_group_id, actor_user_id FROM project_assignment_history "
        "WHERE customer_project_id = %s ORDER BY acted_at ASC",
        (project_id,),
    )


def _assignment_events() -> list[dict[str, Any]]:
    return [
        envelope
        for envelope in published_envelopes()
        if envelope.get("type", "").endswith(".CustomerProjectAssignmentChangeEvent")
    ]


def _outbox_count(cluster: Cluster, project_id: str) -> int:
    rows = cluster.query(
        "SELECT count(*) FROM project_outbox WHERE aggregate_id = %s", (project_id,)
    )
    return int(rows[0][0])


# ===========================================================================
# The integration legs
# ===========================================================================


def test_admin_group_assignment_moves_project_from_unassigned_queue_to_group_queue(
    cluster: Cluster,
) -> None:
    """Spec 'A group assignment moves the project to the group's queue' and
    'Admin assigns a project to a user group': the admin assigns an unassigned
    project to g-1 → 200 with the group owner and no person owner; the shared
    unassigned queue no longer lists it and g-1's queue lists it with the
    group's name; one history row (mode assign) and one event are recorded."""
    _seed_directory(cluster)
    project_id = str(uuid.uuid4())
    _insert_project(cluster, project_id, customer="c-1")

    set_caller(ADMIN)
    assigned = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/assign",
        headers=_idem("atg-admin-group-1"),
        json_body={"targetGroupId": G1_ID},
    )
    assert assigned.status == 200, assigned.body
    assert assigned.body["ownerGroupId"] == G1_ID
    assert assigned.body["ownerGroupName"] == G1_NAME
    assert assigned.body["ownerDisplayName"] == G1_NAME
    assert assigned.body["ownerUserId"] is None

    # The shared unassigned queue no longer lists the project.
    unassigned = call("GET", UNASSIGNED_QUEUE)
    assert unassigned.status == 200, unassigned.body
    assert project_id not in {entry["id"] for entry in unassigned.body}

    # The member reads the group queue: one entry with the group's name.
    set_caller(PM2)
    queue = call("GET", f"{GROUP_QUEUE}?groupId={G1_ID}")
    assert queue.status == 200, queue.body
    [entry] = queue.body
    assert entry["id"] == project_id
    assert entry["customerExternalId"] == "c-1"
    assert entry["ownerGroupName"] == G1_NAME
    assert entry["ownerDisplayName"] == G1_NAME
    assert entry["name"] == "Acme enterprise rollout"

    # Real row state in the migrated schema: group owner set, person owner null.
    owner_user, owner_group = _project_owner(cluster, project_id)
    assert owner_user is None
    assert str(owner_group) == G1_ID
    history = _history(cluster, project_id)
    assert len(history) == 1
    assert history[0][0] == "assign"
    assert history[0][3] is None
    assert str(history[0][4]) == G1_ID
    assert history[0][5] == "admin-1"
    # The project row was seeded directly (no create event); the assignment
    # writes exactly one outbox row.
    assert _outbox_count(cluster, project_id) == 1
    events = _assignment_events()
    assert len(events) == 1
    assert events[0]["data"]["event"]["assignment"]["ownerGroupId"] == G1_ID
    assert events[0]["data"]["event"]["assignment"]["ownerUserId"] is None


def test_member_claims_from_group_queue_clears_group_owner(cluster: Cluster) -> None:
    """Spec 'A project manager claims a project waiting in their group's
    queue': pm-2 (member of g-1, no direct assignment, covered via the group)
    claims → 200 with owner pm-2 and no group owner; the project leaves g-1's
    queue; ``owner_group_id`` is cleared and the history records the previous
    group owner; one event names pm-2."""
    _seed_directory(cluster)
    project_id = str(uuid.uuid4())
    _insert_project(cluster, project_id, customer="c-1", owner_group_id=G1_ID)

    set_caller(PM2)
    claimed = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("atg-member-claim-1"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == "pm-2"
    assert claimed.body.get("ownerGroupId") is None
    assert claimed.body["ownerDisplayName"] == "pm-2@example.com"

    owner_user, owner_group = _project_owner(cluster, project_id)
    assert owner_user == "pm-2"
    assert owner_group is None
    history = _history(cluster, project_id)
    assert len(history) == 1
    assert history[0][0] == "claim"
    assert str(history[0][2]) == G1_ID  # previous_owner_group_id
    assert history[0][3] == "pm-2"
    assert history[0][4] is None
    assert history[0][5] == "pm-2"
    assert _assignment_events()[0]["data"]["event"]["assignment"]["ownerUserId"] == "pm-2"

    # The group queue no longer lists the claimed project.
    queue = call("GET", f"{GROUP_QUEUE}?groupId={G1_ID}")
    assert queue.status == 200, queue.body
    assert queue.body == []


def test_non_member_covering_pm_claim_is_403_and_project_stays_in_group_queue(
    cluster: Cluster,
) -> None:
    """Spec 'A caller outside the group cannot read its queue' / ISS-1 /
    ADV-1 / ADV-7: pm-1 covers c-1 directly but is not a member of g-1; its
    claim is refused 403 with the failing-condition message that does not name
    the group; the project still waits in g-1's queue, ownership is unchanged,
    no history/outbox row and no event are written."""
    _seed_directory(cluster)
    project_id = str(uuid.uuid4())
    _insert_project(cluster, project_id, customer="c-1", owner_group_id=G1_ID)
    outbox_before = _outbox_count(cluster, project_id)

    set_caller(PM1)
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("atg-nonmember-claim-1"),
    )
    _assert_error(refused, 403, "Forbidden")
    assert refused.body["message"] == (
        f"Caller is not a member of the user group that owns project '{project_id}'"
    )
    assert G1_NAME not in str(refused.body)
    assert G1_ID not in str(refused.body)

    owner_user, owner_group = _project_owner(cluster, project_id)
    assert owner_user is None and str(owner_group) == G1_ID
    assert _history(cluster, project_id) == []
    assert _outbox_count(cluster, project_id) == outbox_before
    assert _assignment_events() == []

    # The project still waits in g-1's queue for its members.
    set_caller(PM2)
    queue = call("GET", f"{GROUP_QUEUE}?groupId={G1_ID}")
    assert queue.status == 200, queue.body
    assert [entry["id"] for entry in queue.body] == [project_id]


def test_group_admin_assigns_member_who_then_sees_project_in_my_follow_ups(
    cluster: Cluster,
) -> None:
    """Spec 'Group admin assigns a queued project to a member' and 'Group admin
    assigns a queued project to a member and the member sees it in my
    follow-ups': the group admin assigns pm-2 → 200 with owner pm-2 and no
    group owner; pm-2's myFollowUps lists the project with its owner label."""
    _seed_directory(cluster)
    project_id = str(uuid.uuid4())
    _insert_project(cluster, project_id, customer="c-1", owner_group_id=G1_ID)

    set_caller(GADMIN)
    assigned = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/assign",
        headers=_idem("atg-gadmin-assign-1"),
        json_body={"targetOwner": "pm-2"},
    )
    assert assigned.status == 200, assigned.body
    assert assigned.body["ownerUserId"] == "pm-2"
    assert assigned.body.get("ownerGroupId") is None
    assert assigned.body["ownerDisplayName"] == "pm-2@example.com"

    owner_user, owner_group = _project_owner(cluster, project_id)
    assert owner_user == "pm-2" and owner_group is None
    history = _history(cluster, project_id)
    assert len(history) == 1
    assert history[0][0] == "assign"
    assert str(history[0][2]) == G1_ID
    assert history[0][3] == "pm-2"
    assert history[0][5] == "group-admin-1"

    set_caller(PM2)
    follow_ups = call("GET", FOLLOW_UPS)
    assert follow_ups.status == 200, follow_ups.body
    assert [project["id"] for project in follow_ups.body["projects"]] == [project_id]
    assert follow_ups.body["projects"][0]["ownerDisplayName"] == "pm-2@example.com"

    # The project left g-1's queue.
    queue = call("GET", f"{GROUP_QUEUE}?groupId={G1_ID}")
    assert queue.status == 200, queue.body
    assert queue.body == []


def test_group_owned_project_absent_from_follow_ups_but_listed_for_oversight(
    cluster: Cluster,
) -> None:
    """ADV-5 / spec 'A group-owned project reports the group's name' and 'Owners
    are reported by display name': a group-owned project appears in no user's
    myFollowUps (the follow-up query keys on owner_user_id) while the delivered
    customer-scoped project collection still lists it for a PM who covers the
    customer — with ownerGroupId/ownerGroupName/ownerDisplayName = the group's
    name and no person owner."""
    _seed_directory(cluster)
    project_id = str(uuid.uuid4())
    _insert_project(cluster, project_id, customer="c-1", owner_group_id=G1_ID)

    for caller in (PM1, PM2):
        set_caller(caller)
        follow_ups = call("GET", FOLLOW_UPS)
        assert follow_ups.status == 200, follow_ups.body
        assert follow_ups.body["projects"] == []
        assert project_id not in str(follow_ups.body)

    set_caller(PM1)  # covers c-1 directly — the oversight view's row filter
    listed = call("GET", f"{CUSTOMER_PROJECTS}?customerExternalId=c-1")
    assert listed.status == 200, listed.body
    [entry] = listed.body
    assert entry["id"] == project_id
    assert entry["ownerGroupId"] == G1_ID
    assert entry["ownerGroupName"] == G1_NAME
    assert entry["ownerDisplayName"] == G1_NAME
    assert entry.get("ownerUserId") is None

    detail = call("GET", f"{CUSTOMER_PROJECTS}/{project_id}")
    assert detail.status == 200, detail.body
    assert detail.body["ownerDisplayName"] == G1_NAME
    assert detail.body.get("ownerUserId") is None


def test_task_created_on_group_owned_project_has_no_owner(cluster: Cluster) -> None:
    """Spec 'Task on a group-owned project has no owner': creating a task on a
    group-owned project without an explicit owner yields a task with
    ``owner`` null (the group is not recorded as owner), and it appears in no
    user's follow-ups."""
    _seed_directory(cluster)
    project_id = str(uuid.uuid4())
    _insert_project(cluster, project_id, customer="c-1", owner_group_id=G1_ID)

    set_caller(ADMIN)
    created = call(
        "POST",
        PROJECT_TASKS,
        headers=_idem("atg-task-create-1"),
        json_body={"customerProjectId": project_id, "title": "Install CPE"},
    )
    assert created.status == 201, created.body
    task_id = created.body["id"]
    assert created.body["owner"] is None
    assert "ownerDisplayName" not in created.body or created.body["ownerDisplayName"] is None

    rows = cluster.query(
        "SELECT owner FROM project_task WHERE id = %s", (task_id,)
    )
    assert rows[0][0] is None
    # No person is recorded as the task owner — the group is not a task owner.
    assert rows[0][0] != G1_ID

    for caller in (PM1, PM2, ADMIN):
        set_caller(caller)
        follow_ups = call("GET", FOLLOW_UPS)
        assert follow_ups.status == 200, follow_ups.body
        assert task_id not in {task["id"] for task in follow_ups.body["tasks"]}


def test_group_target_rule_assigns_at_creation_and_deleted_group_leaves_unassigned(
    cluster: Cluster,
) -> None:
    """Spec 'A rule targeting a user group assigns the project to the group's
    queue' and 'A rule whose target group was deleted leaves the project
    unassigned': an active rule to g-1 assigns the project at creation (group
    owner set, in g-1's queue, not in the unassigned queue, one event with mode
    rule); a rule to a group that does not exist leaves creation successful
    with the project in the shared unassigned queue and no assignment."""
    _seed_directory(cluster)
    rule_id = _insert_rule(cluster, priority=1, customer="c-1", target_group_id=G1_ID)

    set_caller(ADMIN)
    created = call(
        "POST",
        CUSTOMER_PROJECTS,
        headers=_idem("atg-rule-create-1"),
        json_body={"customerExternalId": "c-1", "name": "Rule-assigned project"},
    )
    assert created.status == 201, created.body
    project_id = created.body["id"]
    assert created.body["ownerGroupId"] == G1_ID
    assert created.body.get("ownerUserId") is None

    owner_user, owner_group = _project_owner(cluster, project_id)
    assert owner_user is None and str(owner_group) == G1_ID
    history = _history(cluster, project_id)
    assert len(history) == 1
    assert history[0][0] == "rule"
    assert str(history[0][4]) == G1_ID
    assert history[0][5] == rule_id
    events = _assignment_events()
    assert len(events) == 1
    assert events[0]["data"]["event"]["assignment"]["mode"] == "rule"
    assert events[0]["data"]["event"]["assignment"]["ownerGroupId"] == G1_ID

    queue = call("GET", f"{GROUP_QUEUE}?groupId={G1_ID}")
    assert queue.status == 200, queue.body
    assert [entry["id"] for entry in queue.body] == [project_id]
    unassigned = call("GET", UNASSIGNED_QUEUE)
    assert unassigned.status == 200, unassigned.body
    assert project_id not in {entry["id"] for entry in unassigned.body}

    # A rule targeting a group that was deleted (g-2 owns nothing / does not
    # exist here — delete it first) leaves the next project unassigned.
    cluster.execute("DELETE FROM identity_user_group WHERE id = %s", (G2_ID,))
    _insert_rule(cluster, priority=2, customer="c-2", target_group_id=G2_ID)
    second = call(
        "POST",
        CUSTOMER_PROJECTS,
        headers=_idem("atg-rule-create-2"),
        json_body={"customerExternalId": "c-2", "name": "Missing-group rule project"},
    )
    assert second.status == 201, second.body
    second_id = second.body["id"]
    assert second.body.get("ownerGroupId") is None
    assert second.body.get("ownerUserId") is None
    owner_user2, owner_group2 = _project_owner(cluster, second_id)
    assert owner_user2 is None and owner_group2 is None
    assert _history(cluster, second_id) == []
    unassigned2 = call("GET", UNASSIGNED_QUEUE)
    assert unassigned2.status == 200, unassigned2.body
    assert second_id in {entry["id"] for entry in unassigned2.body}


def test_display_names_on_every_owner_reporting_read(cluster: Cluster) -> None:
    """Spec 'Owners are reported by display name': the recorded name wins over
    the email, the email over the identifier, and a user with neither shows the
    identifier; the project, task, collection, myFollowUps and overdue reads
    carry the owner's label in `ownerDisplayName` beside the identifier."""
    _seed_directory(cluster)
    name_project = str(uuid.uuid4())
    email_project = str(uuid.uuid4())
    noemail_project = str(uuid.uuid4())
    _insert_project(cluster, name_project, customer="c-1", owner_user_id="pm-name")
    _insert_project(cluster, email_project, customer="c-1", owner_user_id="pm-email")
    _insert_project(cluster, noemail_project, customer="c-1", owner_user_id="pm-noemail")

    name_task = str(uuid.uuid4())
    due_past = "2026-01-01T00:00:00+00:00"
    _insert_task(cluster, name_task, name_project, owner="pm-name", due_date=due_past)

    set_caller(ADMIN)
    for project_id, owner_id, label in (
        (name_project, "pm-name", "Ann"),
        (email_project, "pm-email", "pm-email@example.com"),
        (noemail_project, "pm-noemail", "pm-noemail"),
    ):
        detail = call("GET", f"{CUSTOMER_PROJECTS}/{project_id}")
        assert detail.status == 200, detail.body
        assert detail.body["ownerUserId"] == owner_id
        assert detail.body["ownerDisplayName"] == label

    task = call("GET", f"{PROJECT_TASKS}/{name_task}")
    assert task.status == 200, task.body
    assert task.body["owner"] == "pm-name"
    assert task.body["ownerDisplayName"] == "Ann"

    collection = call("GET", f"{CUSTOMER_PROJECTS}?customerExternalId=c-1")
    assert collection.status == 200, collection.body
    labels = {entry["id"]: entry["ownerDisplayName"] for entry in collection.body}
    assert labels[name_project] == "Ann"
    assert labels[email_project] == "pm-email@example.com"
    assert labels[noemail_project] == "pm-noemail"

    # The owner's own follow-ups and the read-all overdue view carry the label.
    set_caller(Caller(kind="user", subject="pm-name", roles=("customerProjectManager",)))
    follow_ups = call("GET", FOLLOW_UPS)
    assert follow_ups.status == 200, follow_ups.body
    assert [p["id"] for p in follow_ups.body["projects"]] == [name_project]
    assert follow_ups.body["projects"][0]["ownerDisplayName"] == "Ann"
    assert [t["id"] for t in follow_ups.body["tasks"]] == [name_task]
    assert follow_ups.body["tasks"][0]["ownerDisplayName"] == "Ann"

    set_caller(RO)
    overdue = call("GET", OVERDUE)
    assert overdue.status == 200, overdue.body
    [row] = [entry for entry in overdue.body if entry["id"] == name_task]
    assert row["ownerDisplayName"] == "Ann"


# ===========================================================================
# The deletion guard end-to-end (identity-access WSGI harness, task 8.1)
# ===========================================================================


def _identity_call(method: str, path: str, **kwargs: Any) -> Any:
    with identity_caller_injection():
        return identity_call(method, path, **kwargs)


def test_deletion_guard_end_to_end_against_project_management_stub() -> None:
    """Spec 'A user group that owns projects cannot be deleted', 'Deleting the
    group after its projects are reassigned succeeds' and 'A group that owns
    no project still deletes as delivered' (ADV-3): against the in-process
    project-management stub of the identity-access WSGI harness — 200 empty →
    204 and the group is deleted; a non-empty 200 → 409 naming the owned
    project and nothing deleted (the key stays reusable); a 500 → 503 with
    nothing deleted (the key stays reusable); a malformed SSM value → 503
    ``The policy configuration is unavailable`` with no request made and no
    token sent; the valid SSM value is the validated API Gateway base URL."""
    identity_reset_harness()
    _clear_idempotency()
    with identity_caller_injection():
        # 200 empty → 204, children and group deleted.
        group_id = identity_seed_group(
            "Connectivity PMs",
            admins=["group-admin-contract-sub"],
            members=["pm-two-contract-sub"],
            covered_customers=["customer-b"],
        )
        deleted = _identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "atg-guard-empty"},
        )
        assert deleted.status == 204, deleted.body
        assert deleted.body is None
        assert identity_table_rows("identity_user_group") == []
        assert identity_table_rows("identity_user_group_admin") == []
        assert identity_table_rows("identity_user_group_member") == []
        assert identity_table_rows("identity_user_group_customer") == []

        # 200 non-empty → 409 naming the owned project; nothing deleted; the
        # refused key is reusable after the projects are reassigned.
        identity_reset_harness()
        _clear_idempotency()
        group_id = identity_seed_group(
            "Connectivity PMs",
            admins=["group-admin-contract-sub"],
            members=["pm-two-contract-sub"],
            covered_customers=["customer-b"],
        )
        set_pm_guard_projects(
            [{"id": "proj-1", "name": "Acme Phase 3"}], total=1
        )
        blocked = _identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "atg-guard-409"},
        )
        assert blocked.status == 409, blocked.body
        assert blocked.body["reason"] == "GroupOwnsProjects"
        assert blocked.body["message"] == (
            "User group 'Connectivity PMs' owns projects: proj-1 (Acme Phase 3)"
        )
        assert identity_table_rows("identity_user_group")
        assert identity_table_rows("identity_user_group_admin")
        assert identity_table_rows("identity_user_group_member")
        assert identity_table_rows("identity_user_group_customer")
        assert not [
            row
            for row in identity_table_rows("identity_audit_entry")
            if row.get("action") == "userGroup.delete"
        ]
        guard_requests = pm_guard_requests()
        assert len(guard_requests) == 1
        assert guard_requests[0]["url"] == (
            f"{PM_GUARD_VALID_BASE}/tmf-api/projectManagement/v5/customerProject"
            f"?ownerGroupId={group_id}&fields=id,name&limit=10"
        )
        assert guard_requests[0]["headers"]["Authorization"] == "Bearer contract-token"

        set_pm_guard_empty()
        retried = _identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "atg-guard-409"},
        )
        assert retried.status == 204, retried.body
        assert identity_table_rows("identity_user_group") == []

        # 500 → 503 unreachable, nothing deleted, the key reusable.
        identity_reset_harness()
        _clear_idempotency()
        group_id = identity_seed_group(
            "Connectivity PMs", admins=["group-admin-contract-sub"]
        )
        set_pm_guard_status(500)
        failed = _identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "atg-guard-503"},
        )
        assert failed.status == 503, failed.body
        assert failed.body["reason"] == "ServiceUnavailable"
        assert failed.body["message"] == PM_GUARD_UNREACHABLE_MESSAGE
        assert identity_table_rows("identity_user_group")
        assert not [
            row
            for row in identity_table_rows("identity_audit_entry")
            if row.get("action") == "userGroup.delete"
        ]
        set_pm_guard_empty()
        retried_503 = _identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "atg-guard-503"},
        )
        assert retried_503.status == 204, retried_503.body
        assert identity_table_rows("identity_user_group") == []

        # Malformed SSM value → 503 "The policy configuration is unavailable",
        # no request made, no token sent, nothing deleted.
        identity_reset_harness()
        _clear_idempotency()
        group_id = identity_seed_group(
            "Connectivity PMs", admins=["group-admin-contract-sub"]
        )
        for index, bad_value in enumerate(PM_GUARD_MALFORMED_VALUES[:3]):
            set_pm_endpoint_parameter(bad_value)
            refused = _identity_call(
                "DELETE",
                f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
                headers={"Idempotency-Key": f"atg-guard-ssm-{index}"},
            )
            assert refused.status == 503, refused.body
            assert refused.body["reason"] == "ServiceUnavailable"
            assert refused.body["message"] == PM_GUARD_POLICY_CONFIGURATION_MESSAGE
            assert pm_guard_requests() == []
            assert identity_table_rows("identity_user_group")
        # The valid value runs the guard read and the delete (204).
        set_pm_guard_empty()
        set_pm_endpoint_parameter(PM_GUARD_VALID_BASE)
        recovered = _identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "atg-guard-ssm-0"},
        )
        assert recovered.status == 204, recovered.body
        assert len(pm_guard_requests()) == 1
