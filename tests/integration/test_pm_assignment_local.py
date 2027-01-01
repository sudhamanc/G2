"""Local integration suite: PM assignment, idempotency, concurrency, events
and acceptance immutability (add-pm-assignment-and-checklists, task 12.3).

The real ``project_management`` router/handlers run against a throw-away
**PostgreSQL 16** cluster created from the service's real migrations at
``REPEATABLE READ`` (snapshot isolation + first-writer-wins = SQLSTATE 40001,
the closest local analogue of Aurora DSQL OCC — the ``tests/service_catalog``
harness pattern), with the identity-access migrations applied for the
decision-time directory tables and the shared outbox DDL. Named interleave
points (``Gate``) hold two threads at the same UPDATE so the two-claim race is
deterministic; ``db.transaction`` retries the OCC conflict as a whole and the
loser re-reads the now-owned row and gets 409 ``AlreadyClaimed``.

The other legs (idempotency replay, checklist double completion, recall/bypass
outbox rows, acceptance immutability) drive the real router over the
``tests/contract/project_management_wsgi`` harness with the PostgreSQL
provider and a moto-backed DynamoDB idempotency table.

Run (from the repository root)::

    uv run pytest tests/integration/test_pm_assignment_local.py -q

The suite skips cleanly when ``initdb``/``pg_ctl`` are unavailable.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first: it inserts the service source path and
# sets the env the handlers read at import (the delivered pattern).
from project_management_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    IDEMPOTENCY_TABLE,
    PM_CALLER,
    call,
    caller_injection,
    idempotency_table_env,
    reset_harness,
    set_caller,
)
from project_management import deps, assignment as assignment_handlers
from project_management.domain import assignment as assignment_domain
from galaxy_common.auth import Caller, use_caller
from galaxy_common.handler import parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError

BASE = "/tmf-api/projectManagement/v5"

# Scope the fake AWS credentials the harness sets to this module (the
# ``test_project_documents_local.py`` precedent — do not leak them into a
# combined run with the cloud suites).
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


def _pg_available() -> bool:
    return all(shutil.which(b) for b in ("initdb", "pg_ctl"))


if not _pg_available():  # pragma: no cover - environment dependent
    pytest.skip(
        "local PostgreSQL (initdb/pg_ctl) is not available — 12.3 concurrency "
        "suite cannot run",
        allow_module_level=True,
    )


# ===========================================================================
# The local PostgreSQL cluster (real migrations; REPEATABLE READ OCC)
# ===========================================================================


class Cluster:
    """A temporary PostgreSQL cluster (unix socket only, trust auth)."""

    def __init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="pmpg"))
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


# --- Provider with named interleave points ----------------------------------

#: callbacks ``(thread_name, sql)`` run before every statement (any thread)
hooks: list[Callable[[str, str], None]] = []


class _Conn:
    def __init__(self, raw: psycopg.Connection[Any]) -> None:
        self._raw = raw

    def execute(self, sql: str, params: Any = None) -> Any:
        name = threading.current_thread().name
        for hook in hooks:
            hook(name, sql)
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


class Gate:
    """Hold the first ``parties`` threads that reach a SQL fragment until all
    have arrived (a deterministic named interleave point)."""

    def __init__(self, fragment: str, parties: int = 2, timeout: float = 20.0) -> None:
        self.fragment = fragment
        self.parties = parties
        self.timeout = timeout
        self._lock = threading.Lock()
        self._arrived: set[str] = set()
        self._all = threading.Event()
        hooks.append(self)

    def __call__(self, thread_name: str, sql: str) -> None:
        if self.fragment not in sql:
            return
        with self._lock:
            if thread_name in self._arrived:
                return
            self._arrived.add(thread_name)
            if len(self._arrived) >= self.parties:
                self._all.set()
        self._all.wait(self.timeout)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        hooks.remove(self)


def run_threads(**calls: Callable[[], Any]) -> dict[str, Any]:
    """Run the named callables in parallel threads; return their results
    (or the exception raised)."""

    out: dict[str, Any] = {}

    def wrap(name: str, fn: Callable[[], Any]) -> None:
        try:
            out[name] = fn()
        except BaseException as exc:  # noqa: BLE001 — captured for assertions
            out[name] = exc

    threads = [
        threading.Thread(target=wrap, args=(name, fn), name=name)
        for name, fn in calls.items()
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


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
def _moto_idempotency_table() -> Iterator[None]:
    """One moto-backed DynamoDB with the project-management idempotency table
    (the ``idempotency_table_env()`` wrapper points the shared env var at it)."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _fresh_state(cluster: Cluster) -> None:
    cluster.reset()
    with _http_harness(cluster):
        yield


def _clear_idempotency() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName=IDEMPOTENCY_TABLE,
                Key={a: item[a] for a in key_attrs},
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@contextlib.contextmanager
def _http_harness(cluster: Cluster) -> Iterator[None]:
    """A fresh seedless harness whose DSQL provider is the PostgreSQL cluster."""
    with idempotency_table_env(), caller_injection():
        reset_harness()
        _clear_idempotency()
        deps.set_provider(PgProvider(cluster))
        yield


# ===========================================================================
# Seed helpers (SQL, real tables)
# ===========================================================================


def _seed_identity(cluster: Cluster) -> None:
    """Roles, users and customer assignments: pm-1 and pm-2 are active PMs
    covering c-1 (pm-2 also c-2); pgm-1 is a program manager."""
    cluster.execute(
        "INSERT INTO identity_role (id, name) VALUES "
        "('00000000-0000-4000-8000-000000000001', 'admin'), "
        "('00000000-0000-4000-8000-000000000002', 'customerProjectManager'), "
        "('00000000-0000-4000-8000-000000000003', 'programManager'), "
        "('00000000-0000-4000-8000-000000000004', 'internalReadOnly')"
    )
    for user_id in ("pm-1", "pm-2", "pgm-1", "admin-1", "ro-1"):
        cluster.execute(
            "INSERT INTO identity_user (user_id, status) VALUES (%s, 'active')",
            (user_id,),
        )
    cluster.execute(
        "INSERT INTO identity_user_role (user_id, role_id) VALUES "
        "('pm-1', '00000000-0000-4000-8000-000000000002'), "
        "('pm-2', '00000000-0000-4000-8000-000000000002'), "
        "('pgm-1', '00000000-0000-4000-8000-000000000003'), "
        "('ro-1', '00000000-0000-4000-8000-000000000004')"
    )
    cluster.execute(
        "INSERT INTO identity_customer_assignment (user_id, customer_key) VALUES "
        "('pm-1', 'c-1'), ('pm-2', 'c-1'), ('pm-2', 'c-2')"
    )


def _insert_project(
    cluster: Cluster,
    project_id: str,
    *,
    customer: str = "c-1",
    owner: str | None = None,
    state: str = "active",
    readiness: str = "pending",
    name: str = "Acme enterprise rollout",
) -> None:
    cluster.execute(
        "INSERT INTO project_customer_project "
        "(id, customer_external_id, name, description, state, source, "
        "owner_user_id, execution_readiness) VALUES "
        "(%s, %s, %s, %s, %s, 'manual', %s, %s)",
        (project_id, customer, name, None, state, owner, readiness),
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
    target: str = "pm-1",
) -> None:
    cluster.execute(
        "INSERT INTO project_assignment_rule "
        "(priority, customer_external_id, target_user_id, active) "
        "VALUES (%s, %s, %s, true)",
        (priority, customer, target),
    )


def _outbox_rows(
    cluster: Cluster, aggregate_id: str | None = None
) -> list[dict[str, Any]]:
    if aggregate_id is None:
        rows = cluster.query(
            "SELECT id, aggregate_id, event_type, payload FROM project_outbox "
            "ORDER BY created_at ASC"
        )
    else:
        rows = cluster.query(
            "SELECT id, aggregate_id, event_type, payload FROM project_outbox "
            "WHERE aggregate_id = %s ORDER BY created_at ASC",
            (aggregate_id,),
        )
    return [
        {
            "id": str(row[0]),
            "aggregate_id": str(row[1]),
            "event_type": str(row[2]),
            "payload": row[3],
        }
        for row in rows
    ]


def _history_rows(cluster: Cluster, project_id: str) -> list[dict[str, Any]]:
    rows = cluster.query(
        "SELECT mode, previous_owner_user_id, owner_user_id, actor_user_id, acted_at "
        "FROM project_assignment_history WHERE customer_project_id = %s "
        "ORDER BY acted_at ASC",
        (project_id,),
    )
    return [
        {
            "mode": row[0],
            "previous_owner_user_id": row[1],
            "owner_user_id": row[2],
            "actor_user_id": row[3],
            "acted_at": row[4],
        }
        for row in rows
    ]


# ===========================================================================
# 1. The two-claim race (first-class: one winner, one 409 AlreadyClaimed)
# ===========================================================================

PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000003"
PM_1 = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
PM_2 = Caller(kind="user", subject="pm-2", roles=("customerProjectManager",))


def _claim_request(project_id: str) -> Any:
    return parse_request(
        make_api_event(method="POST", path=f"{BASE}/customerProject/{project_id}/claim")
    )


def test_two_claim_race__one_winner_one_409_one_history_row(
    cluster: Cluster,
) -> None:
    """Spec: 'Concurrent claims resolve to one winner' — two active PMs
    covering the project's customer claim the same unassigned project
    concurrently: exactly one 200, the other 409 ``AlreadyClaimed`` (TMF
    shape), exactly one owner, one history row and one assignment event."""
    _seed_identity(cluster)
    _insert_project(cluster, PROJECT_ID, customer="c-1", owner=None)

    def claim(caller: Caller) -> tuple[int, Any]:
        with use_caller(caller):
            try:
                resp = assignment_handlers.claim_customer_project(
                    _claim_request(PROJECT_ID)
                )
                return resp.status, resp.body
            except TmfApiError as exc:
                return exc.kind.value, {"reason": exc.reason}

    with Gate("UPDATE project_customer_project SET owner_user_id", parties=2):
        out = run_threads(a=lambda: claim(PM_1), b=lambda: claim(PM_2))

    assert all(not isinstance(v, BaseException) for v in out.values()), out
    statuses = sorted(v[0] for v in out.values())
    assert statuses == [200, 409], out

    winner_body = next(v[1] for v in out.values() if v[0] == 200)
    winner = winner_body["ownerUserId"]
    assert winner in {"pm-1", "pm-2"}
    loser_body = next(v[1] for v in out.values() if v[0] == 409)
    assert loser_body["reason"] == "AlreadyClaimed"

    owner_rows = cluster.query(
        "SELECT owner_user_id FROM project_customer_project WHERE id = %s",
        (PROJECT_ID,),
    )
    assert len(owner_rows) == 1 and owner_rows[0][0] == winner

    history = _history_rows(cluster, PROJECT_ID)
    assert len(history) == 1, "exactly one history row"
    assert history[0]["mode"] == "claim"
    assert history[0]["owner_user_id"] == winner
    assert history[0]["actor_user_id"] == winner
    assert history[0]["acted_at"] is not None

    events = [
        row
        for row in _outbox_rows(cluster, PROJECT_ID)
        if row["event_type"] == "CustomerProjectAssignmentChangeEvent"
    ]
    assert len(events) == 1, "exactly one assignment event"
    event_body = events[0]["payload"]["data"]["event"]
    assert event_body["assignment"]["ownerUserId"] == winner
    assert event_body["assignment"]["previousOwnerUserId"] is None
    assert event_body["assignment"]["mode"] == "claim"
    assert "correlationid" in events[0]["payload"]


# ===========================================================================
# 2. Idempotent replay (same Idempotency-Key → same status/body, one row)
# ===========================================================================


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def test_idempotent_replay__same_key_returns_original_and_one_history_row(
    cluster: Cluster,
) -> None:
    """Spec: 'Duplicate assignment submission is idempotent' — the same
    request with the same ``Idempotency-Key`` returns the original status and
    body without re-running the transaction: one history row, one event."""
    _seed_identity(cluster)
    _insert_project(cluster, PROJECT_ID, customer="c-1", owner=None)
    # The injected caller is the harness's fixed PM_CALLER subject; seed the
    # directory for that subject so the coverage guard validates it.
    set_caller(PM_CALLER)
    cluster.execute(
        "INSERT INTO identity_user (user_id, status) VALUES (%s, 'active')",
        (PM_CALLER.subject,),
    )
    cluster.execute(
        "INSERT INTO identity_user_role (user_id, role_id) VALUES "
        "(%s, '00000000-0000-4000-8000-000000000002')",
        (PM_CALLER.subject,),
    )
    cluster.execute(
        "INSERT INTO identity_customer_assignment (user_id, customer_key) VALUES "
        "(%s, 'c-1')",
        (PM_CALLER.subject,),
    )

    first = call(
        "POST",
        f"{BASE}/customerProject/{PROJECT_ID}/claim",
        headers=_idem("key-replay-claim"),
    )
    assert first.status == 200, first.body
    assert first.body["ownerUserId"] == PM_CALLER.subject

    second = call(
        "POST",
        f"{BASE}/customerProject/{PROJECT_ID}/claim",
        headers=_idem("key-replay-claim"),
    )
    assert second.status == 200
    assert second.body == first.body

    history = _history_rows(cluster, PROJECT_ID)
    assert len(history) == 1, "replay must not write a second history row"
    events = _outbox_rows(cluster, PROJECT_ID)
    assert len(events) == 1, "replay must not emit a second event"


# ===========================================================================
# 3. Order-feed DLQ redelivery safety (dedupe + conditional assign 0 rows)
# ===========================================================================


def _order_event_record(
    message_id: str, order_id: str, event_id: str
) -> dict[str, Any]:
    envelope = {
        "detail": {
            "specversion": "1.0",
            "id": event_id,
            "source": "urn:galaxy:product-ordering",
            "type": "galaxy.product-ordering.ProductOrderCreateEvent",
            "subject": order_id,
            "datacontenttype": "application/json",
            "correlationid": f"corr-{event_id}",
            "orderid": order_id,
            "data": {
                "eventId": event_id,
                "eventTime": "2026-12-08T00:00:00+00:00",
                "eventType": "ProductOrderCreateEvent",
                "correlationId": f"corr-{event_id}",
                "event": {},
            },
        }
    }
    return {
        "messageId": message_id,
        "body": json.dumps(envelope),
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": (
            "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-project-management"
        ),
    }


def test_order_feed_redelivery__dedupe_and_conditional_assign_matches_zero_rows(
    cluster: Cluster,
) -> None:
    """A redelivered order-feed event (same ``eventId`` after a DLQ redrive)
    is deduped and changes nothing; the rule-based assignment runs once, and a
    second evaluation on the now-owned project matches 0 rows (the
    conditional ``WHERE owner_user_id IS NULL`` update) and writes no second
    history row or event."""
    from project_management import consumer

    _seed_identity(cluster)
    _insert_rule(cluster, priority=1, customer="c-1", target="pm-1")

    order_id = "po-redeliver-1"
    order = {
        "id": order_id,
        "@type": "ProductOrder",
        "state": "acknowledged",
        "relatedParty": [
            {"role": "customer", "partyOrPartyRole": {"@type": "PartyRef", "id": "c-1"}}
        ],
        "place": [{"@type": "GeographicSite", "code": "site-a", "name": "Site A"}],
        "productOrderItem": [{"id": "oi-1"}],
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
    }
    # Seed the order into the harness's fake order client.
    import project_management_wsgi as pm

    pm.order_client().orders[order_id] = order

    event_id = "evt-redeliver-1"
    first = consumer.handler(
        {"Records": [_order_event_record("m-1", order_id, event_id)]}, None
    )
    assert first == {"batchItemFailures": []}

    projects = cluster.query(
        "SELECT id, owner_user_id FROM project_customer_project WHERE customer_external_id = 'c-1'"
    )
    assert len(projects) == 1
    project_id = str(projects[0][0])
    assert projects[0][1] == "pm-1", "the rule assigned the owner at creation"

    history_first = _history_rows(cluster, project_id)
    assert len(history_first) == 1 and history_first[0]["mode"] == "rule"
    events_first = [
        row
        for row in _outbox_rows(cluster, project_id)
        if row["event_type"] == "CustomerProjectAssignmentChangeEvent"
    ]
    assert len(events_first) == 1

    # DLQ redelivery of the SAME event: dedupe claim rejects it, no effect.
    second = consumer.handler(
        {"Records": [_order_event_record("m-2", order_id, event_id)]}, None
    )
    assert second == {"batchItemFailures": []}
    assert (
        len(
            cluster.query(
                "SELECT id FROM project_customer_project WHERE customer_external_id = 'c-1'"
            )
        )
        == 1
    )
    assert len(_history_rows(cluster, project_id)) == 1
    assert (
        len(
            [
                row
                for row in _outbox_rows(cluster, project_id)
                if row["event_type"] == "CustomerProjectAssignmentChangeEvent"
            ]
        )
        == 1
    )

    # A second rule evaluation (conditional assign on an already-owned
    # project) matches 0 rows and fails safe: no second history row/event.
    assigned_again = assignment_domain.apply_assignment_rules(
        deps.get_provider(),
        project_id=project_id,
        customer_external_id="c-1",
        order_id=order_id,
    )
    assert assigned_again is False, "the conditional assign must match 0 rows"
    assert len(_history_rows(cluster, project_id)) == 1
    assert (
        len(
            [
                row
                for row in _outbox_rows(cluster, project_id)
                if row["event_type"] == "CustomerProjectAssignmentChangeEvent"
            ]
        )
        == 1
    )
    owner_after = cluster.query(
        "SELECT owner_user_id FROM project_customer_project WHERE id = %s",
        (project_id,),
    )
    assert owner_after[0][0] == "pm-1"


# ===========================================================================
# 4. Checklist double completion (idempotent 200, no second event)
# ===========================================================================


def test_checklist_double_completion__idempotent_200_and_one_event(
    cluster: Cluster,
) -> None:
    """Spec: 'Completing an already complete item is an idempotent no-op' —
    the second completion (a different Idempotency-Key) returns 200 with the
    original actor/timestamp and publishes no second checklist event."""
    template = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-dbl-tpl"),
        json_body={
            "kind": "handoff",
            "name": "Handoff",
            "priority": 1,
            "items": [{"label": "Confirm site access", "mandatory": True}],
        },
    )
    assert template.status == 201, template.body
    project = call(
        "POST",
        f"{BASE}/customerProject",
        headers=_idem("key-dbl-project"),
        json_body={"customerExternalId": "c-1", "name": "Double completion"},
    )
    assert project.status == 201, project.body
    project_id = project.body["id"]

    items = cluster.query(
        "SELECT i.id FROM project_checklist_item i "
        "JOIN project_checklist c ON c.id = i.project_checklist_id "
        "WHERE c.customer_project_id = %s AND c.kind = 'handoff'",
        (project_id,),
    )
    assert len(items) == 1
    item_id = str(items[0][0])

    first = call(
        "POST",
        f"{BASE}/projectChecklistItem/{item_id}/complete",
        headers=_idem("key-dbl-complete-1"),
    )
    assert first.status == 200, first.body
    assert first.body["state"] == "complete"
    assert first.body["completedByUserId"] == ADMIN_CALLER.subject
    completed_at = first.body["completedAt"]

    checklist_events = lambda: [
        row
        for row in _outbox_rows(cluster)
        if row["event_type"] == "ProjectChecklistStateChangeEvent"
    ]
    assert len(checklist_events()) == 1

    second = call(
        "POST",
        f"{BASE}/projectChecklistItem/{item_id}/complete",
        headers=_idem("key-dbl-complete-2"),
    )
    assert second.status == 200
    assert second.body["completedByUserId"] == ADMIN_CALLER.subject
    assert second.body["completedAt"] == completed_at
    assert len(checklist_events()) == 1, "no second checklist event"


# ===========================================================================
# 5. Recall writes both outbox rows; bypass writes one state event only
# ===========================================================================


def test_recall_writes_both_outbox_rows_and_bypass_writes_one_state_event(
    cluster: Cluster,
) -> None:
    """Spec: 'Recall publishes a task-assignment event and a task-state event'
    and 'Task bypass publishes a task-state event' — recall writes exactly one
    ``ProjectTaskAssignmentChangeEvent`` (owner null, status open, action
    recalled) and one ``ProjectTaskStateChangeEvent`` (status open) in the
    same transaction; bypass writes exactly one state event (status bypassed)
    and no assignment event."""
    _seed_identity(cluster)
    _insert_project(cluster, PROJECT_ID, customer="c-1", owner="pm-1")
    in_progress_id = "c1c2d3e4-0000-4000-8000-000000000001"
    open_id = "c1c2d3e4-0000-4000-8000-000000000002"
    _insert_task(cluster, in_progress_id, PROJECT_ID, owner="pm-1", status="inProgress")
    _insert_task(
        cluster,
        open_id,
        PROJECT_ID,
        owner="pm-1",
        status="open",
        due_date="2026-12-01T00:00:00+00:00",
    )

    recalled = call(
        "POST",
        f"{BASE}/projectTask/{in_progress_id}/recall",
        headers=_idem("key-recall-integration"),
    )
    assert recalled.status == 200, recalled.body
    assert recalled.body["owner"] is None
    assert recalled.body["status"] == "open"

    recall_rows = _outbox_rows(cluster, in_progress_id)
    types = sorted(row["event_type"] for row in recall_rows)
    assert types == [
        "ProjectTaskAssignmentChangeEvent",
        "ProjectTaskStateChangeEvent",
    ]
    assignment_payload = next(
        row["payload"]
        for row in recall_rows
        if row["event_type"].endswith("ProjectTaskAssignmentChangeEvent")
    )
    event = assignment_payload["data"]["event"]
    assert event["ownerUserId"] is None
    assert event["status"] == "open"
    assert event["action"] == "recalled"
    assert event["actorUserId"] == ADMIN_CALLER.subject
    state_payload = next(
        row["payload"]
        for row in recall_rows
        if row["event_type"].endswith("ProjectTaskStateChangeEvent")
    )
    assert state_payload["data"]["event"]["projectTask"]["status"] == "open"
    assert assignment_payload.get("correlationid")

    bypassed = call(
        "POST",
        f"{BASE}/projectTask/{open_id}/bypass",
        headers=_idem("key-bypass-integration"),
        json_body={"reason": "superseded by task t-2"},
    )
    assert bypassed.status == 200, bypassed.body
    assert bypassed.body["status"] == "bypassed"

    bypass_rows = _outbox_rows(cluster, open_id)
    assert len(bypass_rows) == 1
    assert bypass_rows[0]["event_type"] == "ProjectTaskStateChangeEvent"
    assert bypass_rows[0]["payload"]["data"]["event"]["projectTask"]["status"] == (
        "bypassed"
    )

    actions = cluster.query(
        "SELECT project_task_id, action, actor_user_id, reason FROM project_task_action "
        "ORDER BY acted_at ASC"
    )
    assert len(actions) == 2
    assert {(str(a[0]), a[1]) for a in actions} == {
        (in_progress_id, "recall"),
        (open_id, "bypass"),
    }
    bypass_reason = next(a[3] for a in actions if a[1] == "bypass")
    assert bypass_reason == "superseded by task t-2"


# ===========================================================================
# 6. Second acceptance capture is 409 ImmutableRecord (one row only)
# ===========================================================================


def test_second_acceptance_capture_different_key_is_409_immutable_record(
    cluster: Cluster,
) -> None:
    """Spec: 'Acceptance cannot be captured twice' — completing the reserved
    customer-acceptance item again with a different Idempotency-Key answers
    409 ``ImmutableRecord`` and the acceptance table holds exactly one
    immutable row with the first evidence reference."""
    closure = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-acc-tpl"),
        json_body={
            "kind": "closure",
            "name": "Closure",
            "priority": 1,
            "items": [
                {"label": "Supplier invoice clearance", "mandatory": True},
                {
                    "label": "Customer acceptance",
                    "mandatory": True,
                    "itemKey": "customerAcceptance",
                },
            ],
        },
    )
    assert closure.status == 201, closure.body
    template_id = closure.body["id"]
    project = call(
        "POST",
        f"{BASE}/customerProject",
        headers=_idem("key-acc-project"),
        json_body={
            "customerExternalId": "c-1",
            "name": "Acceptance project",
            "closureTemplateId": template_id,
        },
    )
    assert project.status == 201, project.body
    project_id = project.body["id"]

    items = cluster.query(
        "SELECT i.id, i.label FROM project_checklist_item i "
        "JOIN project_checklist c ON c.id = i.project_checklist_id "
        "WHERE c.customer_project_id = %s AND c.kind = 'closure'",
        (project_id,),
    )
    labels = {row[1]: str(row[0]) for row in items}
    acceptance_item_id = labels["Customer acceptance"]

    first = call(
        "POST",
        f"{BASE}/projectChecklistItem/{acceptance_item_id}/complete",
        headers=_idem("key-acc-complete-1"),
        json_body={"evidenceReference": "ev-1"},
    )
    assert first.status == 200, first.body
    assert first.body["state"] == "complete"

    rows = cluster.query(
        "SELECT accepted_by_user_id, accepted_at, evidence_reference "
        "FROM project_customer_acceptance WHERE customer_project_id = %s",
        (project_id,),
    )
    assert len(rows) == 1
    assert rows[0][0] == ADMIN_CALLER.subject
    assert rows[0][1] is not None
    assert rows[0][2] == "ev-1"

    second = call(
        "POST",
        f"{BASE}/projectChecklistItem/{acceptance_item_id}/complete",
        headers=_idem("key-acc-complete-2"),
        json_body={"evidenceReference": "ev-2"},
    )
    assert second.status == 409, second.body
    assert second.body["reason"] == "ImmutableRecord"
    assert isinstance(second.body, dict) and second.body.get("code")

    rows_after = cluster.query(
        "SELECT accepted_by_user_id, accepted_at, evidence_reference "
        "FROM project_customer_acceptance WHERE customer_project_id = %s",
        (project_id,),
    )
    assert len(rows_after) == 1
    assert rows_after[0] == rows[0], "the acceptance row is unchanged"


# ===========================================================================
# 7. Group coverage: claim and assignment target coverage on local Postgres
# ===========================================================================


def _seed_demo_customers(cluster: Cluster) -> None:
    cluster.execute(
        "INSERT INTO identity_demo_customer (customer_key, name) VALUES "
        "('c-1', 'Customer one'), ('c-2', 'Customer two')"
    )


def _seed_user_group(
    cluster: Cluster,
    group_id: str,
    *,
    admins: tuple[str, ...] = (),
    members: tuple[str, ...] = (),
    covered_customers: tuple[str, ...] = (),
) -> None:
    """Seed the four identity_user_group* tables (migrations 0015–0018)."""
    cluster.execute(
        "INSERT INTO identity_user_group (id, name, name_normalized) VALUES (%s, %s, %s)",
        (uuid.UUID(group_id), f"Group {group_id[-4:]}", f"group-{group_id[-4:]}"),
    )
    for user_id in admins:
        cluster.execute(
            "INSERT INTO identity_user_group_admin (group_id, user_id) VALUES (%s, %s)",
            (uuid.UUID(group_id), user_id),
        )
    for user_id in members:
        cluster.execute(
            "INSERT INTO identity_user_group_member (group_id, user_id) VALUES (%s, %s)",
            (uuid.UUID(group_id), user_id),
        )
    for customer_key in covered_customers:
        cluster.execute(
            "INSERT INTO identity_user_group_customer (group_id, customer_key) "
            "VALUES (%s, %s)",
            (uuid.UUID(group_id), customer_key),
        )


def test_group_membership_grants_claim_and_assign_target_coverage_local(
    cluster: Cluster,
) -> None:
    """Spec (identity-access): 'Group coverage satisfies the claim and
    assignment target check' — over the real DSQL-subset Postgres schema
    (migrations 0015–0021 applied): pm-1 covers c-2 only through a group
    membership and claims a c-2 project; a group-covered PM is a valid assign
    target; removal revokes both on the next request; a group admin who is not
    a member is not a valid target."""
    _seed_identity(cluster)
    _seed_demo_customers(cluster)
    # A PM with no direct assignment (the group-covered / group-admin target).
    cluster.execute(
        "INSERT INTO identity_user (user_id, status) VALUES ('pm-grp', 'active')"
    )
    cluster.execute(
        "INSERT INTO identity_user_role (user_id, role_id) "
        "SELECT 'pm-grp', id FROM identity_role WHERE name = 'customerProjectManager'"
    )

    claim_one = "b1c2d3e4-0000-4000-8000-000000000031"
    claim_two = "b1c2d3e4-0000-4000-8000-000000000032"
    assign_one = "b1c2d3e4-0000-4000-8000-000000000033"
    assign_two = "b1c2d3e4-0000-4000-8000-000000000034"
    admin_target_project = "b1c2d3e4-0000-4000-8000-000000000035"
    for project_id in (claim_one, claim_two, assign_one, assign_two, admin_target_project):
        _insert_project(cluster, project_id, customer="c-2", owner=None)

    group_one = "b1c2d3e4-0000-4000-8000-000000000101"
    group_two = "b1c2d3e4-0000-4000-8000-000000000102"

    # Before group membership: pm-1 (direct c-1 only) cannot claim c-2.
    set_caller(PM_1)
    denied = call(
        "POST",
        f"{BASE}/customerProject/{claim_one}/claim",
        headers=_idem("key-local-group-claim-before"),
    )
    assert denied.status == 400, denied.body
    assert denied.body["reason"] == "InvalidTarget"

    # Group membership grants the group's covered customer on the next request.
    _seed_user_group(
        cluster,
        group_one,
        admins=("pm-1",),
        members=("pm-1",),
        covered_customers=("c-2",),
    )
    claimed = call(
        "POST",
        f"{BASE}/customerProject/{claim_one}/claim",
        headers=_idem("key-local-group-claim-after"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == PM_1.subject
    history = _history_rows(cluster, claim_one)
    assert len(history) == 1 and history[0]["mode"] == "claim"

    # Removal revokes claim coverage on the next request.
    cluster.execute(
        "DELETE FROM identity_user_group_member WHERE group_id = %s AND user_id = %s",
        (uuid.UUID(group_one), PM_1.subject),
    )
    revoked = call(
        "POST",
        f"{BASE}/customerProject/{claim_two}/claim",
        headers=_idem("key-local-group-claim-revoked"),
    )
    assert revoked.status == 400, revoked.body
    assert revoked.body["reason"] == "InvalidTarget"

    # Assignment target: pm-grp has no direct assignment; group membership
    # makes it a valid c-2 target.
    _seed_user_group(
        cluster,
        group_two,
        admins=("pm-grp",),
        members=("pm-grp",),
        covered_customers=("c-2",),
    )
    set_caller(ADMIN_CALLER)
    assigned = call(
        "POST",
        f"{BASE}/customerProject/{assign_one}/assign",
        headers=_idem("key-local-group-assign"),
        json_body={"targetOwner": "pm-grp"},
    )
    assert assigned.status == 200, assigned.body
    assert assigned.body["ownerUserId"] == "pm-grp"

    # Removal revokes target coverage on the next assignment; the admin of
    # group-two (not a member afterwards) is also refused — a group admin who
    # is not a member covers nothing.
    cluster.execute(
        "DELETE FROM identity_user_group_member WHERE group_id = %s AND user_id = %s",
        (uuid.UUID(group_two), "pm-grp"),
    )
    revoked_target = call(
        "POST",
        f"{BASE}/customerProject/{assign_two}/assign",
        headers=_idem("key-local-group-assign-revoked"),
        json_body={"targetOwner": "pm-grp"},
    )
    assert revoked_target.status == 400, revoked_target.body
    assert revoked_target.body["reason"] == "InvalidTarget"

    admin_only_target = call(
        "POST",
        f"{BASE}/customerProject/{admin_target_project}/assign",
        headers=_idem("key-local-group-admin-target"),
        json_body={"targetOwner": "pm-grp"},
    )
    assert admin_only_target.status == 400, admin_only_target.body
    assert admin_only_target.body["reason"] == "InvalidTarget"
    assert _history_rows(cluster, admin_target_project) == []
    assert cluster.query(
        "SELECT COUNT(*) FROM identity_user_group_member WHERE group_id = %s",
        (uuid.UUID(group_two),),
    ) == [(0,)]


def test_seeded_galaxy_pm_role_record_permits_claim_local(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec (identity-access): 'Seeded project manager holds the project-manager
    role record' / 'Seeded project manager claims a project it covers' — the
    deployed seed code writes galaxy-pm's ``customerProjectManager`` role record
    and customer-a assignment against the real schema; galaxy-pm then claims an
    unassigned customer-a project with an Idempotency-Key and becomes its
    owner."""
    seed_path = ROOT / "infra" / "lambda" / "seed" / "tests" / "test_seed.py"
    sys.path.insert(0, str(ROOT / "infra" / "lambda" / "seed" / "src"))
    spec = importlib.util.spec_from_file_location("seed_test_helpers_pm", seed_path)
    assert spec is not None and spec.loader is not None
    seed_helpers = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = seed_helpers
    spec.loader.exec_module(seed_helpers)

    import psycopg
    from galaxy_seed.store import DsqlSeedStore

    monkeypatch.setenv("GALAXY_DSQL_HOST", "localhost")
    monkeypatch.setenv("GALAXY_DSQL_USER", "galaxy")
    conn = psycopg.connect(cluster.dsn(), autocommit=True)
    store = DsqlSeedStore()
    cognito = seed_helpers.FakeCognito()
    with patch.object(DsqlSeedStore, "_connect", lambda self: conn):
        seed_helpers._seed(cognito, seed_helpers.FakeSecretsManager(), store)
    pm_sub = cognito.users[seed_helpers.PM_USERNAME]["sub"]

    # The seed created identity_demo_customer customer-a and the assignment.
    project_id = "b1c2d3e4-0000-4000-8000-000000000041"
    _insert_project(cluster, project_id, customer="customer-a", owner=None)
    set_caller(
        Caller(
            kind="user",
            subject=pm_sub,
            roles=("customerProjectManager",),
        )
    )
    claimed = call(
        "POST",
        f"{BASE}/customerProject/{project_id}/claim",
        headers=_idem("key-seeded-pm-claim"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == pm_sub
    history = _history_rows(cluster, project_id)
    assert len(history) == 1 and history[0]["mode"] == "claim"
    assert history[0]["owner_user_id"] == pm_sub
