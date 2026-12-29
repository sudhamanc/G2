"""Unit tests for the project-management DSQL migration custom resource
(add-project-management-core task 7.2 — the product-ordering ICA-02 pattern).

Proves, with an in-memory fake connection (no AWS, no cluster):
- every bundled migration is applied in version order, one statement per
  transaction (DSQL rule 9), and recorded in ``schema_migrations``;
- re-running applies nothing (idempotent — the deploy re-run gate holds);
- ``CREATE INDEX ASYNC`` and ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT`` jobs
  are waited on via ``sys.wait_for_job`` (RC-IA-4 — the delivered
  integration-hub runner precedent);
- the bundled ``sql/`` directory is byte-identical to
  ``services/project-management/migrations/`` + ``services/project-management/outbox/``
  (the single source of truth — the copies can never drift silently);
- the CFN handler runs migrations on Create/Update and is a no-op on Delete.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from galaxy_project_management_migrations.handler import lambda_handler
from galaxy_project_management_migrations.migrate import (
    SCHEMA_MIGRATIONS_DDL,
    _is_async_ddl,
    _strip_sql_comments,
    run_migrations,
)

BUNDLED_SQL_DIR = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_project_management_migrations"
    / "sql"
)
SERVICE_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[4]
    / "services"
    / "project-management"
    / "migrations"
)
SERVICE_OUTBOX_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "project-management" / "outbox"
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
        if _is_async_ddl(sql):
            self.job_seq += 1
            return FakeResult([(f"job-{self.job_seq}",)])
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
    # The CREATE statements only — the ALTER TABLE migrations (0115 source
    # columns / 0116 NOT VALID CHECK / 0117 async validate —
    # add-appointment-flowback) are not CREATE statements, so the DDL count is
    # below the migration count (the delivered integration-hub runner
    # precedent). The expected count is derived from the bundled files, so it
    # can never drift silently.
    expected_create = sum(
        1
        for p in BUNDLED_SQL_DIR.glob("*.sql")
        if _strip_sql_comments(p.read_text(encoding="utf-8"))
        .upper()
        .startswith(("CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX"))
    )
    assert len(ddl_statements) == expected_create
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


def test_async_index_jobs_are_waited_on() -> None:
    conn = FakeConn()
    run_migrations(conn, BUNDLED_SQL_DIR)

    waits = [
        (sql, params)
        for sql, params in zip(conn.statements, conn.params, strict=True)
        if sql.startswith("CALL sys.wait_for_job")
    ]
    # Every async DDL migration (CREATE [UNIQUE] INDEX ASYNC — the design §2
    # index set plus the add-appointment-flowback 0118/0120/0121 indexes —
    # and the 0117 ALTER TABLE ASYNC VALIDATE CONSTRAINT job, RC-IA-4) returns
    # a job id that is waited on before the version is recorded.
    async_ddl = [s for s in conn.statements if _is_async_ddl(_strip_sql_comments(s))]
    assert len(waits) == len(async_ddl)
    assert all(params == (f"job-{i + 1}",) for i, (_, params) in enumerate(waits))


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


# ------------------------------------------------- interrupted-run recovery


class _DuplicateTableError(Exception):
    """Duck-typed psycopg ``DuplicateTable`` (sqlstate 42P07)."""

    sqlstate = "42P07"


def test_interrupted_run_recovers_an_orphaned_async_index(tmp_path: Path) -> None:
    # One plain table migration + one CREATE INDEX ASYNC migration whose index
    # a previous (killed) run already created: the statement fails with the
    # duplicate error, pg_indexes confirms the index, so the version is
    # recorded and the run continues.
    (tmp_path / "0001_tbl.sql").write_text("CREATE TABLE t (id int);", encoding="utf-8")
    (tmp_path / "0002_idx.sql").write_text(
        "CREATE INDEX ASYNC t_idx\n  ON t (id);", encoding="utf-8"
    )

    class OrphanConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            if _is_async_ddl(sql) and "t_idx" in sql:
                raise _DuplicateTableError('relation "t_idx" already exists')
            if sql.startswith("SELECT indexname FROM pg_indexes"):
                return FakeResult([("t_idx",)])
            return super().execute(sql, params)

    conn = OrphanConn()
    applied = run_migrations(conn, tmp_path)

    assert applied == ["0001_tbl", "0002_idx"]
    assert conn.applied == {"0001_tbl", "0002_idx"}
    assert not any(s.startswith("CALL sys.wait_for_job") for s in conn.statements)


def test_duplicate_error_without_the_index_is_raised(tmp_path: Path) -> None:
    (tmp_path / "0001_idx.sql").write_text(
        "CREATE INDEX ASYNC t_idx\n  ON t (id);", encoding="utf-8"
    )

    class MissingIndexConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            if _is_async_ddl(sql) and "t_idx" in sql:
                raise _DuplicateTableError('relation "t_idx" already exists')
            if sql.startswith("SELECT indexname FROM pg_indexes"):
                return FakeResult([])  # the index is NOT there — a real failure
            return super().execute(sql, params)

    with pytest.raises(_DuplicateTableError):
        run_migrations(MissingIndexConn(), tmp_path)


def test_already_exists_on_a_non_index_statement_is_raised(tmp_path: Path) -> None:
    # The recovery applies ONLY to CREATE … INDEX ASYNC: a CREATE TABLE that
    # hits "already exists" (e.g. a half-applied table migration) must fail.
    (tmp_path / "0001_tbl.sql").write_text("CREATE TABLE t (id int);", encoding="utf-8")

    class TableDupConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            if sql.startswith("CREATE TABLE"):
                raise _DuplicateTableError('relation "t" already exists')
            return super().execute(sql, params)

    with pytest.raises(_DuplicateTableError):
        run_migrations(TableDupConn(), tmp_path)


class _MessageOnlyDuplicateError(Exception):
    """An ``already exists`` error WITHOUT a ``sqlstate`` attribute (RC-3b)."""


def test_message_only_duplicate_error_recovers_when_index_exists(
    tmp_path: Path,
) -> None:
    # _already_exists also matches on the message when no sqlstate is present:
    # a driver that raises a plain exception carrying "already exists" still
    # triggers the interrupted-run recovery (index verified -> version recorded).
    (tmp_path / "0001_idx.sql").write_text(
        "CREATE INDEX ASYNC t_idx\n  ON t (id);", encoding="utf-8"
    )

    class MessageOnlyConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            if _is_async_ddl(sql) and "t_idx" in sql:
                raise _MessageOnlyDuplicateError('relation "t_idx" already exists')
            if sql.startswith("SELECT indexname FROM pg_indexes"):
                return FakeResult([("t_idx",)])
            return super().execute(sql, params)

    applied = run_migrations(MessageOnlyConn(), tmp_path)

    assert applied == ["0001_idx"]


def test_unique_index_recovery_form(tmp_path: Path) -> None:
    # CREATE UNIQUE INDEX ASYNC is the same recovery shape as CREATE INDEX
    # ASYNC (_is_create_index_async matches both forms).
    (tmp_path / "0001_uidx.sql").write_text(
        "CREATE UNIQUE INDEX ASYNC t_uidx\n  ON t (id);", encoding="utf-8"
    )

    class UniqueOrphanConn(FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            if _is_async_ddl(sql) and "t_uidx" in sql:
                raise _DuplicateTableError('relation "t_uidx" already exists')
            if sql.startswith("SELECT indexname FROM pg_indexes"):
                return FakeResult([("t_uidx",)])
            return super().execute(sql, params)

    applied = run_migrations(UniqueOrphanConn(), tmp_path)

    assert applied == ["0001_uidx"]


# ------------------------------------------------------------------- parity


def test_bundled_sql_is_byte_identical_to_service_migrations() -> None:
    """The bundled copies are the single source of truth's mirror.

    ``services/project-management/migrations/`` + ``services/project-management/outbox/``
    are the sources of truth; this package bundles byte-identical copies so the
    custom-resource asset is self-contained. If a migration changes, this test
    fails and the copies must be re-synced (``cp
    services/project-management/migrations/*.sql services/project-management/outbox/*.sql
    infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/sql/``).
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
        "project-management-migrations/src/galaxy_project_management_migrations/sql/ "
        "from services/project-management/migrations/ + services/project-management/outbox/"
    )
    for name, content in source.items():
        assert bundled[name] == content, f"{name} drifted from the source migrations"


# The add-pm-assignment-and-checklists migration set (task 2.5) is pinned
# explicitly: the directory-wide parity test above derives its expected set
# from services/project-management/migrations/, so a file missing from BOTH
# sides would still pass it. This list pins the 0029-0051 files named by the
# task so every one of them must be present in the bundle byte-identical to
# its services source.
PM_ASSIGNMENT_MIGRATIONS = (
    "0029_project_owner_and_readiness.sql",
    "0030_drop_project_task_status_check.sql",
    "0031_project_task_owner_nullable_and_bypassed.sql",
    "0032_project_assignment_history.sql",
    "0033_project_assignment_rule.sql",
    "0034_project_task_action.sql",
    "0035_project_checklist_template.sql",
    "0036_project_checklist_template_item.sql",
    "0037_project_checklist.sql",
    "0038_project_checklist_item.sql",
    "0039_project_customer_acceptance.sql",
    "0040_idx_project_customer_project_unassigned.sql",
    "0041_idx_project_task_status_due.sql",
    "0042_idx_project_task_owner_status.sql",
    "0043_idx_project_assignment_history_project.sql",
    "0044_idx_project_assignment_rule_active.sql",
    "0045_uq_project_checklist_project_kind.sql",
    "0046_idx_project_checklist_item_checklist.sql",
    "0047_idx_project_checklist_item_assignee.sql",
    "0048_idx_project_task_action_task.sql",
    "0049_uq_project_customer_acceptance_project.sql",
    "0050_add_project_readiness_check.sql",
    "0051_backfill_project_execution_readiness.sql",
)


def test_pm_assignment_migrations_0029_to_0051_are_bundled_verbatim() -> None:
    for name in PM_ASSIGNMENT_MIGRATIONS:
        source = SERVICE_MIGRATIONS_DIR / name
        bundled = BUNDLED_SQL_DIR / name
        assert source.is_file(), f"{name} is missing from {SERVICE_MIGRATIONS_DIR}"
        assert bundled.is_file(), (
            f"{name} is missing from the bundled sql/ — re-sync "
            "infra/lambda/project-management-migrations/src/"
            "galaxy_project_management_migrations/sql/ from "
            "services/project-management/migrations/"
        )
        assert bundled.read_bytes() == source.read_bytes(), (
            f"{name} drifted from services/project-management/migrations/"
        )


# ------------------------------------------------------------------ handler


def test_handler_create_runs_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_project_management_migrations.handler as handler_mod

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
    import galaxy_project_management_migrations.handler as handler_mod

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
    import galaxy_project_management_migrations.handler as handler_mod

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
