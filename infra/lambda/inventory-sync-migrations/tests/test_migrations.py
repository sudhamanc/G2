"""Unit tests for the inventory-sync DSQL migration custom resource
(add-inventory-sync task 8.2 — the product-ordering/service-catalog ICA-02 pattern).

Proves, with an in-memory fake connection (no AWS, no cluster):
- every bundled migration is applied in version order, one statement per
  transaction (DSQL rule 9), and recorded in ``schema_migrations``;
- re-running applies nothing (idempotent — the deploy re-run gate holds);
- ``CREATE INDEX ASYNC`` jobs are waited on via ``sys.wait_for_job``;
- the bundled ``sql/`` directory is byte-identical to
  ``services/inventory-sync/migrations/`` + ``services/inventory-sync/outbox/``
  (the single source of truth — the copies can never drift silently);
- the seed step inserts the three assignments (product/service → the simulator
  registry entry, resource → NULL) with ``ON CONFLICT DO NOTHING`` (a re-deploy
  never wipes an operator's assignment change);
- the CFN handler runs migrations + seed on Create/Update and is a no-op on Delete.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from galaxy_inventory_sync_migrations.handler import lambda_handler
from galaxy_inventory_sync_migrations.migrate import (
    SCHEMA_MIGRATIONS_DDL,
    _is_async_index_ddl,
    _strip_sql_comments,
    run_migrations,
)
from galaxy_inventory_sync_migrations.seed import SEED_SYSTEM_ID, seed_assignments

BUNDLED_SQL_DIR = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_inventory_sync_migrations"
    / "sql"
)
SERVICE_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "inventory-sync" / "migrations"
)
SERVICE_OUTBOX_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "inventory-sync" / "outbox"
)

#: The full mirror of services/inventory-sync/migrations (33 files: 6 tables
#: incl. the 2 adoption ones, 15 async indexes, 8 ALTERs, 4 CHECK-constraint
#: files) + the 2 outbox files (1 table + 1 async index). 16 of the 35 are
#: async-index migrations.
EXPECTED_FILE_COUNT = 35
EXPECTED_ASYNC_INDEX_COUNT = 16
#: The CREATE TABLE/INDEX statements among the 35 files (the 8 ALTERs and the
#: 4 CHECK-constraint files are not DDL by the test's prefix filter):
#: 7 tables (4 core + 2 adoption + the outbox table) + 16 async indexes.
EXPECTED_DDL_STATEMENT_COUNT = 23


class FakeResult:
    """Minimal execute() result (psycopg cursor surface)."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeConn:
    """In-memory DSQL connection fake recording every statement.

    ``schema_migrations`` is a set of applied versions; DDL statements are
    recorded in order. ``CREATE INDEX ASYNC`` statements return a job id so
    the wait path is exercised. Assignment inserts are recorded so the seed
    test can assert the three rows.
    """

    def __init__(self, applied: set[str] | None = None) -> None:
        self.applied: set[str] = set(applied or ())
        self.statements: list[str] = []
        self.params: list[tuple[Any, ...] | None] = []
        self.transaction_depth = 0
        self.max_transaction_depth = 0
        self.job_seq = 0

    @contextmanager
    def transaction(self) -> Any:
        self.transaction_depth += 1
        self.max_transaction_depth = max(
            self.max_transaction_depth, self.transaction_depth
        )
        try:
            yield self
        finally:
            self.transaction_depth -= 1

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        self.statements.append(sql)
        self.params.append(params)
        if sql == SCHEMA_MIGRATIONS_DDL:
            return FakeResult([])
        if sql == "SELECT version FROM schema_migrations":
            return FakeResult([(version,) for version in sorted(self.applied)])
        if sql.startswith("INSERT INTO schema_migrations"):
            assert params is not None
            self.applied.add(str(params[0]))
            return FakeResult([])
        if _is_async_index_ddl(sql):
            self.job_seq += 1
            return FakeResult([(f"job-{self.job_seq}",)])
        return FakeResult([])


# ------------------------------------------------------------- runner behavior


def test_applies_all_bundled_migrations_in_order() -> None:
    conn = FakeConn()
    applied = run_migrations(conn, BUNDLED_SQL_DIR)

    expected = sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))
    assert len(expected) == EXPECTED_FILE_COUNT
    assert applied == expected

    # The bookkeeping table is created first, then one DDL per migration, each
    # recorded in schema_migrations (one statement per transaction — DSQL rule 9).
    assert conn.statements[0] == SCHEMA_MIGRATIONS_DDL
    ddl_statements = [
        s
        for s in conn.statements
        if s != SCHEMA_MIGRATIONS_DDL
        and _strip_sql_comments(s)
        .upper()
        .startswith(("CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX"))
    ]
    assert len(ddl_statements) == EXPECTED_DDL_STATEMENT_COUNT
    assert conn.applied == set(expected)
    # Never nested: each statement commits in its own transaction.
    assert conn.max_transaction_depth == 1


def test_rerun_applies_nothing() -> None:
    first = FakeConn()
    run_migrations(first, BUNDLED_SQL_DIR)
    versions = set(first.applied)

    second = FakeConn(applied=versions)
    applied = run_migrations(second, BUNDLED_SQL_DIR)

    assert applied == []
    # Only the bookkeeping DDL + the version read; no migration DDL re-run.
    assert second.statements == [
        SCHEMA_MIGRATIONS_DDL,
        "SELECT version FROM schema_migrations",
    ]


def test_async_index_jobs_are_waited_on() -> None:
    conn = FakeConn()
    run_migrations(conn, BUNDLED_SQL_DIR)

    waits = [
        (sql, params)
        for sql, params in zip(conn.statements, conn.params, strict=True)
        if sql.startswith("CALL sys.wait_for_job")
    ]
    # Every async-index migration returns a job id that is waited on before the
    # version is recorded.
    assert len(waits) == EXPECTED_ASYNC_INDEX_COUNT


# ------------------------------------------------------------------- parity


def test_bundled_sql_is_byte_identical_to_service_migrations() -> None:
    """The bundled copies are the single source of truth's mirror.

    ``services/inventory-sync/migrations/`` + ``services/inventory-sync/outbox/``
    are the sources of truth; this package bundles byte-identical copies so the
    custom-resource asset is self-contained. If a migration changes, this test
    fails and the copies must be re-synced.
    """
    bundled = {p.name: p.read_bytes() for p in BUNDLED_SQL_DIR.glob("*.sql")}
    source = {
        p.name: p.read_bytes()
        for d in (SERVICE_MIGRATIONS_DIR, SERVICE_OUTBOX_DIR)
        for p in d.glob("*.sql")
    }

    assert bundled, "the bundled sql directory must not be empty"
    assert set(bundled) == set(source), (
        "migration file sets diverged — re-sync "
        "infra/lambda/inventory-sync-migrations/src/galaxy_inventory_sync_migrations/sql/ "
        "from services/inventory-sync/migrations/ + services/inventory-sync/outbox/"
    )
    for name, content in source.items():
        assert bundled[name] == content, f"{name} drifted from the source migrations"


# ---------------------------------------------------------------------- seed


def test_seed_inserts_the_three_assignments() -> None:
    conn = FakeConn()
    seeded = seed_assignments(conn)

    assert seeded == ["product", "service", "resource"]
    inserts = [
        (sql, params)
        for sql, params in zip(conn.statements, conn.params, strict=True)
        if sql.startswith("INSERT INTO inventory_assignment")
    ]
    assert len(inserts) == 3
    # product + service → the simulator registry entry; resource → NULL.
    assert inserts[0][1] == ("product", SEED_SYSTEM_ID, "migration-seed")
    assert inserts[1][1] == ("service", SEED_SYSTEM_ID, "migration-seed")
    assert inserts[2][1] == ("resource", None, "migration-seed")
    # Every insert is ON CONFLICT DO NOTHING (a re-deploy never overwrites an
    # operator's assignment change).
    for sql, _ in inserts:
        assert "ON CONFLICT (inventory_type) DO NOTHING" in sql
    # The seed is DML in a single transaction (never mixed with DDL).
    assert conn.max_transaction_depth == 1


# ------------------------------------------------------------------ handler


def test_handler_create_runs_migrations_and_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import galaxy_inventory_sync_migrations.handler as handler_mod

    conn = FakeConn()
    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)

    event = {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "ResourceProperties": {},
    }
    response = lambda_handler(event, None)

    assert response["PhysicalResourceId"] == "migrations"
    assert response["Data"]["status"] == "migrated"
    assert response["Data"]["applied"] == EXPECTED_FILE_COUNT
    assert response["Data"]["seeded"] == ["product", "service", "resource"]
    assert conn.applied == {p.stem for p in BUNDLED_SQL_DIR.glob("*.sql")}


def test_handler_update_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_inventory_sync_migrations.handler as handler_mod

    conn = FakeConn(applied={p.stem for p in BUNDLED_SQL_DIR.glob("*.sql")})
    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)

    event = {
        "RequestType": "Update",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "PhysicalResourceId": "migrations",
        "ResourceProperties": {},
    }
    response = lambda_handler(event, None)

    assert response["Data"]["applied"] == 0
    # The seed still runs (ON CONFLICT DO NOTHING — no-op for existing rows).
    assert response["Data"]["seeded"] == ["product", "service", "resource"]


def test_handler_delete_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_inventory_sync_migrations.handler as handler_mod

    # Delete must not build a connection (no DSQL).
    monkeypatch.setattr(
        handler_mod,
        "_connect",
        lambda: pytest.fail("Delete must not connect to DSQL"),
    )

    event = {
        "RequestType": "Delete",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "PhysicalResourceId": "migrations",
        "ResourceProperties": {},
    }
    response = lambda_handler(event, None)

    assert response["PhysicalResourceId"] == "migrations"
