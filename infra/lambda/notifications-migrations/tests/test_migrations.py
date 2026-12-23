"""Unit tests for the notifications DSQL migration custom resource
(add-notification-service task 8.1 — the project-management ICA-02 pattern).

Proves, with an in-memory fake connection (no AWS, no cluster):
- every bundled migration is applied in version order, one statement per
  transaction (DSQL rule 9), and recorded in ``schema_migrations``;
- re-running applies nothing (idempotent — the deploy re-run gate holds);
- ``CREATE INDEX ASYNC`` jobs are waited on via ``sys.wait_for_job`` (RC-IA-4);
- the bundled ``sql/`` directory is byte-identical to
  ``services/notifications/migrations/`` (the single source of truth — the
  copies can never drift silently);
- the TM-7(b) role bootstrap: ``CREATE ROLE galaxy WITH LOGIN`` + one
  ``AWS IAM GRANT galaxy TO '<arn>'`` per ``RuntimeRoleArns`` entry + the
  schema/table GRANTs; a duplicate role is tolerated (re-runs); a malformed
  ARN fails the CR;
- the CFN handler runs migrations + the bootstrap on Create/Update and is a
  no-op on Delete.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from galaxy_notifications_migrations.handler import lambda_handler
from galaxy_notifications_migrations.migrate import (
    SCHEMA_MIGRATIONS_DDL,
    _is_async_ddl,
    _strip_sql_comments,
    run_migrations,
)

BUNDLED_SQL_DIR = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_notifications_migrations"
    / "sql"
)
SERVICE_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "notifications" / "migrations"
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
    recorded in order. Async DDL (``CREATE [UNIQUE] INDEX ASYNC``) statements
    return a job id so the wait path is exercised. ``role_exists`` drives the
    CREATE ROLE duplicate path.
    """

    def __init__(
        self,
        applied: set[str] | None = None,
        role_exists: bool = False,
        fail_wait_times: int = 0,
    ) -> None:
        self.applied: set[str] = set(applied or ())
        self.role_exists = role_exists
        self.statements: list[str] = []
        self.params: list[tuple[Any, ...] | None] = []
        self.transaction_depth = 0
        self.max_transaction_depth = 0
        self.job_seq = 0
        # Number of upcoming ``CALL sys.wait_for_job`` invocations that raise a
        # transient DSQL serialization conflict (OC002) before succeeding.
        self.fail_wait_times = fail_wait_times
        self.wait_calls = 0
        # DSQL rule 9 tracking: the statements issued inside each transaction
        # block (autocommit statements outside a transaction are not tracked).
        self.tx_statements: list[list[str]] = []
        self._current_tx: list[str] | None = None

    @contextmanager
    def transaction(self) -> Any:
        self.transaction_depth += 1
        self.max_transaction_depth = max(
            self.max_transaction_depth, self.transaction_depth
        )
        self._current_tx = []
        try:
            yield self
        finally:
            self.transaction_depth -= 1
            if self._current_tx is not None:
                self.tx_statements.append(self._current_tx)
            self._current_tx = None

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        self.statements.append(sql)
        self.params.append(params)
        if self._current_tx is not None:
            self._current_tx.append(sql)
        if sql == SCHEMA_MIGRATIONS_DDL:
            return FakeResult([])
        if sql == "SELECT version FROM schema_migrations":
            return FakeResult([(version,) for version in sorted(self.applied)])
        if sql.startswith("INSERT INTO schema_migrations"):
            assert params is not None
            self.applied.add(str(params[0]))
            return FakeResult([])
        if sql.startswith("CREATE ROLE"):
            if self.role_exists:
                from psycopg.errors import DuplicateObject

                raise DuplicateObject(f"role exists: {sql}")
            self.role_exists = True
            return FakeResult([])
        if _is_async_ddl(sql):
            self.job_seq += 1
            return FakeResult([(f"job-{self.job_seq}",)])
        if sql.startswith("CALL sys.wait_for_job"):
            self.wait_calls += 1
            if self.wait_calls <= self.fail_wait_times:
                from psycopg import errors as pg_errors

                # A transient DSQL OCC conflict (OC002) — psycopg models it as
                # SerializationFailure (SQLSTATE 40001).
                raise pg_errors.SerializationFailure(
                    "system setting has changed (OC002)"
                )
            return FakeResult([])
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
    # Every async DDL migration (CREATE [UNIQUE] INDEX ASYNC) returns a job id
    # that is waited on before the version is recorded.
    async_ddl = [s for s in conn.statements if _is_async_ddl(_strip_sql_comments(s))]
    assert len(waits) == len(async_ddl)
    assert all(params == (f"job-{i + 1}",) for i, (_, params) in enumerate(waits))


def test_wait_for_job_retries_transient_occ_conflict() -> None:
    """A transient DSQL serialization conflict (OC002) on the idempotent
    ``sys.wait_for_job`` wait is retried, not fatal (the notifications deploy
    failure: ``SerializationFailure: system setting has changed (OC002)``).

    The first two wait invocations raise the conflict; the migration still
    completes (every version applied) and the waits are retried until they
    succeed. ``sleep`` is a no-op so the jittered backoff does not stall the
    test.
    """
    conn = FakeConn(fail_wait_times=2)
    applied = run_migrations(conn, BUNDLED_SQL_DIR, sleep=lambda _s: None)

    expected = sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))
    assert applied == expected
    assert conn.applied == set(expected)
    # More wait invocations than async DDL statements: the two transient
    # failures were retried (each retried wait eventually succeeded).
    async_ddl = [s for s in conn.statements if _is_async_ddl(_strip_sql_comments(s))]
    assert conn.wait_calls > len(async_ddl)


def test_wait_for_job_gives_up_after_the_retry_bound() -> None:
    """A *persistent* serialization conflict is not retried forever: once the
    bounded attempts are exhausted the error surfaces (the migration fails
    loudly rather than hanging)."""
    from galaxy_notifications_migrations.migrate import _WAIT_MAX_ATTEMPTS

    # Fail every wait invocation -> the bound is exhausted and the error raises.
    conn = FakeConn(fail_wait_times=_WAIT_MAX_ATTEMPTS + 5)
    with pytest.raises(Exception, match="OC002"):
        run_migrations(conn, BUNDLED_SQL_DIR, sleep=lambda _s: None)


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

    ``services/notifications/migrations/`` is the source of truth; this package
    bundles byte-identical copies so the custom-resource asset is self-contained.
    If a migration changes, this test fails and the copies must be re-synced
    (``cp services/notifications/migrations/*.sql
    infra/lambda/notifications-migrations/src/galaxy_notifications_migrations/sql/``).
    """
    bundled = {p.name: p.read_bytes() for p in BUNDLED_SQL_DIR.glob("*.sql")}
    source = {p.name: p.read_bytes() for p in SERVICE_MIGRATIONS_DIR.glob("*.sql")}

    assert bundled, "the bundled sql directory must not be empty"
    assert set(bundled) == set(source), (
        "migration file sets diverged — re-sync infra/lambda/"
        "notifications-migrations/src/galaxy_notifications_migrations/sql/ "
        "from services/notifications/migrations/"
    )
    for name, content in source.items():
        assert bundled[name] == content, f"{name} drifted from the source migrations"


# ------------------------------------------------------- TM-7(b) role bootstrap

_ROLE_ARNS = [
    "arn:aws:iam::123456789012:role/NotificationsApiRole",
    "arn:aws:iam::123456789012:role/NotificationsConsumerRole",
]


def test_bootstrap_creates_role_grants_and_privileges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn()
    import galaxy_notifications_migrations.handler as handler_mod

    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)
    event = {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "ResourceProperties": {"RuntimeRoleArns": ",".join(_ROLE_ARNS)},
    }
    response = lambda_handler(event, None)

    assert response["Data"]["roleCreated"] is True
    assert response["Data"]["iamGrants"] == len(_ROLE_ARNS)
    assert "CREATE ROLE galaxy WITH LOGIN" in conn.statements
    for arn in _ROLE_ARNS:
        assert f"AWS IAM GRANT galaxy TO '{arn}'" in conn.statements
    # No `GRANT USAGE ON SCHEMA public` — DSQL rejects it ("feature not
    # supported on system entity"); public's USAGE is implicit by default.
    assert not any(s.startswith("GRANT USAGE ON SCHEMA") for s in conn.statements)
    assert (
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO galaxy"
        in conn.statements
    )


def test_bootstrap_tolerates_an_existing_role(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConn(role_exists=True)
    import galaxy_notifications_migrations.handler as handler_mod

    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)
    event = {
        "RequestType": "Update",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "PhysicalResourceId": "notifications-migrations",
        "ResourceProperties": {"RuntimeRoleArns": _ROLE_ARNS[0]},
    }
    response = lambda_handler(event, None)

    assert response["Data"]["roleCreated"] is False
    assert f"AWS IAM GRANT galaxy TO '{_ROLE_ARNS[0]}'" in conn.statements


def test_bootstrap_rejects_a_malformed_role_arn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn()
    import galaxy_notifications_migrations.handler as handler_mod

    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)
    event = {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "ResourceProperties": {"RuntimeRoleArns": "not-an-arn; DROP TABLE x"},
    }
    with pytest.raises(RuntimeError, match="Migrations failed"):
        lambda_handler(event, None)


def test_no_transaction_bundles_multiple_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DSQL rule 9 regression guard: no transaction may bundle more than one
    statement. DSQL rejects it with ``FeatureNotSupported: multiple ddl
    statements not supported in a transaction`` — the exact failure the
    role-bootstrap's two bundled ``GRANT``s caused on the live re-deploy
    (handler.py). Runs the full Create path (migrations + bootstrap) and
    asserts every transaction block carries a single statement."""
    import galaxy_notifications_migrations.handler as handler_mod

    conn = FakeConn()
    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)
    event = {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "ResourceProperties": {"RuntimeRoleArns": ",".join(_ROLE_ARNS)},
    }
    lambda_handler(event, None)

    assert conn.tx_statements, "the Create path must use transaction blocks"
    for tx in conn.tx_statements:
        assert len(tx) <= 1, f"transaction bundles multiple statements: {tx}"


# ------------------------------------------------------------------ handler


def test_handler_create_runs_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_notifications_migrations.handler as handler_mod

    conn = FakeConn()
    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)

    event = {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "ResourceProperties": {"RuntimeRoleArns": _ROLE_ARNS[0]},
    }
    response = lambda_handler(event, None)

    expected = sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))
    assert response["PhysicalResourceId"] == "notifications-migrations"
    assert response["Data"]["status"] == "migrated"
    assert response["Data"]["applied"] == len(expected)
    assert conn.applied == set(expected)


def test_handler_update_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_notifications_migrations.handler as handler_mod

    conn = FakeConn(applied={p.stem for p in BUNDLED_SQL_DIR.glob("*.sql")})
    monkeypatch.setattr(handler_mod, "_connect", lambda: conn)

    event = {
        "RequestType": "Update",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Migrations",
        "PhysicalResourceId": "notifications-migrations",
        "ResourceProperties": {"RuntimeRoleArns": _ROLE_ARNS[0]},
    }
    response = lambda_handler(event, None)

    assert response["Data"]["status"] == "migrated"
    assert response["Data"]["applied"] == 0


def test_handler_delete_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_notifications_migrations.handler as handler_mod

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
        "PhysicalResourceId": "notifications-migrations",
        "ResourceProperties": {},
    }
    response = lambda_handler(event, None)

    assert response["PhysicalResourceId"] == "notifications-migrations"
