"""Unit tests for the orchestration DSQL migration custom resource
(add-orchestration task 7.2 — the product-ordering ICA-02 pattern).

Proves, with an in-memory fake connection (no AWS, no cluster):
- every bundled migration is applied in version order, one statement per
  transaction (DSQL rule 9), and recorded in ``schema_migrations``;
- re-running applies nothing (idempotent — the deploy re-run gate holds);
- async DDL jobs (``CREATE [UNIQUE] INDEX ASYNC`` and ``ALTER TABLE ASYNC …
  VALIDATE CONSTRAINT``) are waited on via ``sys.wait_for_job`` before the
  version is recorded;
- the bundled ``sql/`` directory is byte-identical to
  ``services/orchestration/migrations/`` + ``services/orchestration/outbox/``
  (the single source of truth — the copies can never drift silently);
- the CFN handler runs migrations on Create/Update and is a no-op on Delete.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from galaxy_orchestration_migrations.handler import lambda_handler
from galaxy_orchestration_migrations.migrate import (
    SCHEMA_MIGRATIONS_DDL,
    _is_async_ddl,
    _strip_sql_comments,
    run_migrations,
)

BUNDLED_SQL_DIR = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_orchestration_migrations"
    / "sql"
)
SERVICE_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "orchestration" / "migrations"
)
SERVICE_OUTBOX_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "orchestration" / "outbox"
)


class FakeResult:
    """Minimal execute() result (psycopg cursor surface)."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeConn:
    """In-memory DSQL connection fake recording every statement.

    ``schema_migrations`` is a set of applied versions; DDL statements are
    recorded in order. Async DDL statements (``CREATE [UNIQUE] INDEX ASYNC``
    and ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT``) return a job id so the
    wait path is exercised.
    """

    def __init__(self, applied: set[str] | None = None) -> None:
        self.applied: set[str] = set(applied or ())
        self.statements: list[str] = []
        self.params: list[tuple[Any, ...] | None] = []
        self.transaction_depth = 0
        self.max_transaction_depth = 0
        self.job_seq = 0
        self.job_by_sql: dict[str, str] = {}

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
        if _is_async_ddl(sql):
            self.job_seq += 1
            job_id = f"job-{self.job_seq}"
            self.job_by_sql[sql] = job_id
            return FakeResult([(job_id,)])
        return FakeResult([])


# ------------------------------------------------------------- runner behavior


def test_applies_all_bundled_migrations_in_order() -> None:
    conn = FakeConn()
    applied = run_migrations(conn, BUNDLED_SQL_DIR)

    # The bundled set is the source of truth's mirror (the parity test below);
    # the runner applies every version, in order, exactly once.
    expected = sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))
    assert expected, "the bundled sql directory must not be empty"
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
    # 0024 (ALTER TABLE ADD COLUMN input_values — add-entity-audit-trail) is an
    # ALTER, not a CREATE prefix: applied and recorded like every other version,
    # but counted separately (same treatment as the product-ordering bundle's
    # installed-base ALTERs).
    alter_statements = [
        s
        for s in conn.statements
        if s != SCHEMA_MIGRATIONS_DDL
        and _strip_sql_comments(s).upper().startswith("ALTER TABLE")
    ]
    assert len(ddl_statements) + len(alter_statements) == len(expected)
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


def test_partial_rerun_resumes_where_it_stopped() -> None:
    first = FakeConn()
    all_versions = run_migrations(first, BUNDLED_SQL_DIR)
    # Simulate a crash after the first four versions were recorded.
    partial = FakeConn(applied=set(all_versions[:4]))

    applied = run_migrations(partial, BUNDLED_SQL_DIR)

    assert applied == all_versions[4:]
    assert partial.applied == set(all_versions)


def test_async_ddl_jobs_are_waited_on() -> None:
    conn = FakeConn()
    run_migrations(conn, BUNDLED_SQL_DIR)

    waits = [
        (sql, params)
        for sql, params in zip(conn.statements, conn.params, strict=True)
        if sql.startswith("CALL sys.wait_for_job")
    ]
    # Every async DDL migration (CREATE [UNIQUE] INDEX ASYNC and ALTER TABLE
    # ASYNC … VALIDATE CONSTRAINT) returns a job id that is waited on before
    # the version is recorded (the design › Data model index set — the async
    # indexes across the five tables plus the outbox published_at index — and
    # the 0028/0030/0032 constraint validations).
    async_ddl = [s for s in conn.statements if _is_async_ddl(_strip_sql_comments(s))]
    assert len(waits) == len(async_ddl)
    assert all(params == (f"job-{i + 1}",) for i, (_, params) in enumerate(waits))


def test_validate_constraint_jobs_are_waited_on() -> None:
    """0028/0030/0032 are ALTER TABLE ASYNC ... VALIDATE CONSTRAINT (m-3404).

    DSQL returns a ``job_id`` for an async constraint validation, exactly as
    for ``CREATE INDEX ASYNC``. The runner must wait on that job via
    ``sys.wait_for_job`` before recording the version, so a failed validation
    fails the migration instead of being silently recorded as applied.
    """
    conn = FakeConn()
    run_migrations(conn, BUNDLED_SQL_DIR)

    validate_versions = (
        "0028_validate_ck_orchestration_plan_item_sla_basis_source",
        "0030_validate_ck_orchestration_plan_item_derived_status",
        "0032_validate_ck_orchestration_plan_lead_time_days",
    )
    for version in validate_versions:
        sql = (BUNDLED_SQL_DIR / f"{version}.sql").read_text(encoding="utf-8")
        assert _strip_sql_comments(sql).lower().startswith("alter table async")

        ddl_index = conn.statements.index(sql)
        wait_sql = conn.statements[ddl_index + 1]
        wait_params = conn.params[ddl_index + 1]
        assert wait_sql == "CALL sys.wait_for_job(%s)"
        assert wait_params == (conn.job_by_sql[sql],)

        # The version is recorded only after the job is waited on.
        insert_index = next(
            i
            for i, (s, p) in enumerate(zip(conn.statements, conn.params, strict=True))
            if s.startswith("INSERT INTO schema_migrations") and p == (version,)
        )
        assert ddl_index + 1 < insert_index


def test_failed_validate_job_fails_the_migration() -> None:
    """A failing validation job raises and the version is not recorded (m-3404)."""
    version = "0028_validate_ck_orchestration_plan_item_sla_basis_source"
    validate_sql = (BUNDLED_SQL_DIR / f"{version}.sql").read_text(encoding="utf-8")

    class FailingWaitConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            validate_job = self.job_by_sql.get(validate_sql)
            if sql == "CALL sys.wait_for_job(%s)" and params == (validate_job,):
                raise RuntimeError("validation job failed")
            return super().execute(sql, params)

    conn = FailingWaitConn()
    with pytest.raises(RuntimeError, match="validation job failed"):
        run_migrations(conn, BUNDLED_SQL_DIR)

    assert version not in conn.applied


def test_wait_falls_back_to_polling_when_no_job_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoJobConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            result = super().execute(sql, params)
            if _is_async_ddl(sql):
                return FakeResult([])  # no job id (e.g. a fake)
            return result

    sleeps: list[float] = []
    conn = NoJobConn()
    # First poll: one job in progress; second poll: none left.
    polls = {"n": 0}
    original_execute = conn.execute

    def polling_execute(sql: str, params: tuple[Any, ...] | None = None) -> Any:
        if sql.startswith("SELECT job_id FROM sys.jobs"):
            polls["n"] += 1
            return FakeResult([("job-x",)] if polls["n"] == 1 else [])
        return original_execute(sql, params)

    conn.execute = polling_execute  # type: ignore[method-assign]
    run_migrations(conn, BUNDLED_SQL_DIR, sleep=sleeps.append, poll_interval_s=0.5)

    assert sleeps == [0.5]  # slept once, then saw no in-progress jobs


def test_wait_gives_up_on_a_stuck_job() -> None:
    class StuckJobConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            if sql.startswith("SELECT job_id FROM sys.jobs"):
                return FakeResult([("job-stuck",)])
            result = super().execute(sql, params)
            if _is_async_ddl(sql):
                return FakeResult([])
            return result

    with pytest.raises(RuntimeError, match="still in progress"):
        run_migrations(
            StuckJobConn(),
            BUNDLED_SQL_DIR,
            sleep=lambda _s: None,
            poll_interval_s=0.001,
            max_wait_s=0.01,
        )


def test_non_migration_sql_files_are_ignored(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("not a migration", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not a migration", encoding="utf-8")
    (tmp_path / "0001_ok.sql").write_text("CREATE TABLE ok (id int);", encoding="utf-8")

    conn = FakeConn()
    applied = run_migrations(conn, tmp_path)

    assert applied == ["0001_ok"]


# ------------------------------------------------------------------- parity


def test_bundled_sql_is_byte_identical_to_service_migrations() -> None:
    """The bundled copies are the single source of truth's mirror.

    ``services/orchestration/migrations/`` + ``services/orchestration/outbox/``
    are the sources of truth; this package bundles byte-identical copies so the
    custom-resource asset is self-contained. If a migration changes, this test
    fails and the copies must be re-synced (``cp
    services/orchestration/migrations/*.sql services/orchestration/outbox/*.sql
    infra/lambda/orchestration-migrations/src/galaxy_orchestration_migrations/sql/``).
    """
    bundled = {p.name: p.read_bytes() for p in BUNDLED_SQL_DIR.glob("*.sql")}
    source = {
        p.name: p.read_bytes()
        for d in (SERVICE_MIGRATIONS_DIR, SERVICE_OUTBOX_DIR)
        for p in d.glob("*.sql")
    }

    assert bundled, "the bundled sql directory must not be empty"
    assert set(bundled) == set(source), (
        "migration file sets diverged — re-sync infra/lambda/"
        "orchestration-migrations/src/galaxy_orchestration_migrations/sql/ "
        "from services/orchestration/migrations/ + services/orchestration/outbox/"
    )
    for name, content in source.items():
        assert bundled[name] == content, f"{name} drifted from the source migrations"


# ------------------------------------------------------------------ handler


def test_handler_create_runs_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_orchestration_migrations.handler as handler_mod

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

    expected = sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))
    assert response["PhysicalResourceId"] == "migrations"
    assert response["Data"] == {"status": "migrated", "applied": len(expected)}
    assert conn.applied == set(expected)


def test_handler_update_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_orchestration_migrations.handler as handler_mod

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

    assert response["Data"] == {"status": "migrated", "applied": 0}


def test_handler_delete_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_orchestration_migrations.handler as handler_mod

    # Delete must not build a connection (no DSQL).
    monkeypatch.setattr(
        handler_mod,
        "_connect",
        lambda: pytest.fail("Delete must not connect"),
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
