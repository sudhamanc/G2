"""Unit tests for the product-catalog DSQL migration custom resource
(add-product-catalog task 6.1 — the event-hub/identity-access ICA-02 pattern).

Proves, with an in-memory fake connection (no AWS, no cluster):
- every bundled migration is applied in version order, one statement per
  transaction (DSQL rule 9), and recorded in ``schema_migrations``;
- re-running applies nothing (idempotent — the deploy re-run gate holds);
- ``CREATE INDEX ASYNC`` and ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT``
  jobs are waited on via ``sys.wait_for_job`` (task 1.2 — the swap-style
  migrations depend on validated constraints);
- the bundled ``sql/`` directory is byte-identical to
  ``services/product-catalog/migrations/`` + ``services/product-catalog/outbox/``
  (the single source of truth — the copies can never drift silently);
- the CFN handler runs migrations on Create/Update and is a no-op on Delete.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from galaxy_product_catalog_migrations.handler import lambda_handler
from galaxy_product_catalog_migrations.migrate import (
    SCHEMA_MIGRATIONS_DDL,
    _is_async_ddl,
    _strip_sql_comments,
    run_migrations,
)

BUNDLED_SQL_DIR = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_product_catalog_migrations"
    / "sql"
)
SERVICE_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "product-catalog" / "migrations"
)
SERVICE_OUTBOX_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "product-catalog" / "outbox"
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
    recorded in order. Async DDL (``CREATE [UNIQUE] INDEX ASYNC`` and
    ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT``) statements return a job id
    so the wait path is exercised.
    """

    def __init__(self, applied: set[str] | None = None) -> None:
        self.applied: set[str] = set(applied or ())
        self.statements: list[str] = []
        self.params: list[Sequence[Any] | None] = []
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

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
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
            return FakeResult([(f"job-{self.job_seq}",)])
        return FakeResult([])


# ------------------------------------------------------------- runner behavior


def test_applies_all_bundled_migrations_in_order() -> None:
    conn = FakeConn()
    applied = run_migrations(conn, BUNDLED_SQL_DIR)

    expected = sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))
    # 31 files = 29 product-catalog migrations (0001-0029, incl. the
    # add-catalog-effective-dates-and-promotion 0011-0029 set: environment
    # columns, effective-date windows, promotion request + family guard,
    # audit records and their async indexes) + the 2 outbox files.
    assert (
        len(expected) == 31
    )  # five tables (four product_* + product_reference_data) + six async
    # indexes (0005–0007, 0009–0010 + the outbox published_at index) + the
    # outbox table + the 0011-0029 set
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
    # 22 CREATE statements: the original 12 + 10 new CREATEs in 0011-0029
    # (0019/0021/0022/0026-0029 indexes + 0023/0024/0025 tables).
    # ALTER/UPDATE/DROP migrations run but are not CREATEs.
    assert len(ddl_statements) == 22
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


# ------------------------------------------------- resume safety (deploy-3)


class _DuplicateTableError(Exception):
    """``psycopg.errors.DuplicateTable`` stand-in (SQLSTATE 42P07)."""

    sqlstate = "42P07"


class _DuplicateObjectError(Exception):
    """``psycopg.errors.DuplicateObject`` stand-in (SQLSTATE 42710)."""

    sqlstate = "42710"


def _all_versions() -> list[str]:
    return sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))


def test_duplicate_index_resume_records_and_continues() -> None:
    """Deploy-3 finding (2026-12-21): a previous partial run COMMITTED an
    async index statement (the job created the index) but died before the
    version was recorded (a Lambda timeout inside the job wait). The retry
    gets DuplicateTable, proves the index exists via ``pg_indexes``, records
    the version and continues — instead of failing every retry forever."""
    target = "0021_idx_product_spec_environment"
    applied = {v for v in _all_versions() if v != target}

    class PartialRunConn(FakeConn):
        def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
            stripped = _strip_sql_comments(sql)
            if stripped.startswith("CREATE INDEX ASYNC idx_product_spec_environment"):
                raise _DuplicateTableError(
                    'relation "idx_product_spec_environment" already exists'
                )
            if sql.startswith("SELECT indexname FROM pg_indexes"):
                assert params == ("idx_product_spec_environment",)
                return FakeResult([("idx_product_spec_environment",)])
            return super().execute(sql, params)

    conn = PartialRunConn(applied=applied)
    result = run_migrations(conn, BUNDLED_SQL_DIR)

    assert result == [target]
    assert conn.applied == set(_all_versions())
    inserts = [
        p
        for s, p in zip(conn.statements, conn.params, strict=True)
        if s.startswith("INSERT INTO schema_migrations")
    ]
    assert (target,) in inserts


def test_duplicate_object_without_existing_object_reraises() -> None:
    """DuplicateTable with NO existing object is a genuine error — it must
    re-raise (the resume path only fires when the object is provably there)."""
    target = "0021_idx_product_spec_environment"
    applied = {v for v in _all_versions() if v != target}

    class GhostIndexConn(FakeConn):
        def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
            stripped = _strip_sql_comments(sql)
            if stripped.startswith("CREATE INDEX ASYNC idx_product_spec_environment"):
                raise _DuplicateTableError(
                    'relation "idx_product_spec_environment" already exists'
                )
            if sql.startswith("SELECT indexname FROM pg_indexes"):
                return FakeResult([])  # the index is NOT there
            return super().execute(sql, params)

    conn = GhostIndexConn(applied=applied)
    with pytest.raises(_DuplicateTableError):
        run_migrations(conn, BUNDLED_SQL_DIR)
    assert target not in conn.applied


def test_duplicate_constraint_resume_records() -> None:
    """The same resume path covers ``ADD CONSTRAINT`` (duplicate_object): a
    previous partial run added the constraint but died before recording the
    version; ``pg_constraint`` proves it exists."""
    target = "0013_product_spec_environment_check"
    applied = {v for v in _all_versions() if v != target}

    class PartialConstraintConn(FakeConn):
        def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
            stripped = _strip_sql_comments(sql)
            if stripped.startswith("ALTER TABLE product_specification"):
                raise _DuplicateObjectError(
                    'constraint "ck_product_spec_environment" for relation '
                    '"product_specification" already exists'
                )
            if sql.startswith("SELECT conname FROM pg_constraint"):
                assert params == (
                    "ck_product_spec_environment",
                    "product_specification",
                )
                return FakeResult([("ck_product_spec_environment",)])
            return super().execute(sql, params)

    conn = PartialConstraintConn(applied=applied)
    result = run_migrations(conn, BUNDLED_SQL_DIR)

    assert result == [target]
    assert conn.applied == set(_all_versions())


def test_async_index_jobs_are_waited_on() -> None:
    conn = FakeConn()
    run_migrations(conn, BUNDLED_SQL_DIR)

    waits = [
        (sql, params)
        for sql, params in zip(conn.statements, conn.params, strict=True)
        if sql.startswith("CALL sys.wait_for_job")
    ]
    # Every async DDL migration (the thirteen async-index migrations
    # 0005/0006/0007 + 0009/0010 + the outbox published_at index +
    # 0019/0021/0022 + 0026-0029, plus the two VALIDATE-constraint jobs
    # 0014/0018 — task 1.2) returns a job id that is waited on before the
    # version is recorded.
    expected_jobs = sum(
        1
        for p in BUNDLED_SQL_DIR.glob("*.sql")
        if _is_async_ddl(_strip_sql_comments(p.read_text()))
    )
    assert expected_jobs == 15  # 13 async indexes + 2 VALIDATE CONSTRAINTs
    assert len(waits) == expected_jobs
    assert all(params == (f"job-{i + 1}",) for i, (_, params) in enumerate(waits))


def test_validate_constraint_jobs_are_waited_on() -> None:
    """Task 1.2: ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT`` jobs are awaited.

    Every VALIDATE migration must be followed by a ``CALL sys.wait_for_job``
    before its version is recorded in ``schema_migrations`` (a failing
    validation fails the migration instead of being recorded as applied),
    and a synchronous ``ADD CONSTRAINT … NOT VALID`` (no ``ASYNC`` keyword)
    must NOT trigger a wait.
    """
    conn = FakeConn()
    run_migrations(conn, BUNDLED_SQL_DIR)

    validate_files = sorted(
        p.name
        for p in BUNDLED_SQL_DIR.glob("*.sql")
        if _is_async_ddl(_strip_sql_comments(p.read_text()))
        and _strip_sql_comments(p.read_text()).lower().startswith("alter table async")
    )
    assert validate_files == [
        "0014_product_spec_environment_validate.sql",
        "0018_product_spec_valid_window_validate.sql",
    ]

    # Walk the recorded statements: every async DDL statement is immediately
    # followed by its wait; every synchronous NOT VALID ADD CONSTRAINT is not.
    statements = conn.statements
    for i, sql in enumerate(statements):
        stripped = _strip_sql_comments(sql).lower()
        if stripped.startswith("alter table async"):
            assert statements[i + 1].startswith("CALL sys.wait_for_job"), (
                f"{sql!r} was not waited on"
            )
        elif "add constraint" in stripped and "not valid" in stripped:
            assert not statements[i + 1].startswith("CALL sys.wait_for_job"), (
                f"synchronous ADD CONSTRAINT must not wait: {sql!r}"
            )


def test_wait_falls_back_to_polling_when_no_job_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoJobConn(FakeConn):
        def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
            result = super().execute(sql, params)
            if _is_async_ddl(sql):
                return FakeResult([])  # no job id (e.g. a fake)
            return result

    sleeps: list[float] = []
    conn = NoJobConn()
    # First poll: one job in progress; second poll: none left.
    polls = {"n": 0}
    original_execute = conn.execute

    def polling_execute(sql: str, params: Sequence[Any] | None = None) -> Any:
        if sql.startswith("SELECT job_id FROM sys.jobs"):
            polls["n"] += 1
            return FakeResult([("job-x",)] if polls["n"] == 1 else [])
        return original_execute(sql, params)

    conn.execute = polling_execute  # type: ignore[method-assign]
    run_migrations(conn, BUNDLED_SQL_DIR, sleep=sleeps.append, poll_interval_s=0.5)

    assert sleeps == [0.5]  # slept once, then saw no in-progress jobs


def test_wait_gives_up_on_a_stuck_job() -> None:
    class StuckJobConn(FakeConn):
        def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any:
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

    ``services/product-catalog/migrations/`` + ``services/product-catalog/outbox/``
    are the sources of truth; this package bundles byte-identical copies so the
    custom-resource asset is self-contained. If a migration changes, this test
    fails and the copies must be re-synced (``cp
    services/product-catalog/migrations/*.sql services/product-catalog/outbox/*.sql
    infra/lambda/product-catalog-migrations/src/galaxy_product_catalog_migrations/sql/``).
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
        "product-catalog-migrations/src/galaxy_product_catalog_migrations/sql/ "
        "from services/product-catalog/migrations/ + services/product-catalog/outbox/"
    )
    for name, content in source.items():
        assert bundled[name] == content, f"{name} drifted from the source migrations"


# ------------------------------------------------------------------ handler


def test_handler_create_runs_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_product_catalog_migrations.handler as handler_mod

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
    assert response["Data"] == {"status": "migrated", "applied": 31}
    assert conn.applied == {p.stem for p in BUNDLED_SQL_DIR.glob("*.sql")}


def test_handler_update_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_product_catalog_migrations.handler as handler_mod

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
    import galaxy_product_catalog_migrations.handler as handler_mod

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

    assert response == {"PhysicalResourceId": "migrations"}


def test_handler_failure_is_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_product_catalog_migrations.handler as handler_mod

    def boom() -> Any:
        raise ValueError("internal detail that must not be echoed")

    monkeypatch.setattr(handler_mod, "_connect", boom)

    event = {"RequestType": "Create", "ResourceProperties": {}}
    with pytest.raises(RuntimeError) as excinfo:
        lambda_handler(event, None)

    assert "internal detail" not in str(excinfo.value)
