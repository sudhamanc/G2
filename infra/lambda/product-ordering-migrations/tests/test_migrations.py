"""Unit tests for the product-ordering DSQL migration custom resource
(add-product-ordering task 7.2 — the product-catalog/identity-access ICA-02 pattern).

Proves, with an in-memory fake connection (no AWS, no cluster):
- every bundled migration is applied in version order, one statement per
  transaction (DSQL rule 9), and recorded in ``schema_migrations``;
- re-running applies nothing (idempotent — the deploy re-run gate holds);
- async DDL jobs (``CREATE INDEX ASYNC`` and the 0019
  ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT``) are waited on via
  ``sys.wait_for_job`` (RC-IA-4);
- the bundled ``sql/`` directory is byte-identical to
  ``services/product-ordering/migrations/`` + ``services/product-ordering/outbox/``
  (the single source of truth — the copies can never drift silently);
- the CFN handler runs migrations on Create/Update and is a no-op on Delete.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from galaxy_product_ordering_migrations.handler import lambda_handler
from galaxy_product_ordering_migrations.migrate import (
    SCHEMA_MIGRATIONS_DDL,
    _is_async_ddl,
    _strip_sql_comments,
    run_migrations,
)

BUNDLED_SQL_DIR = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "galaxy_product_ordering_migrations"
    / "sql"
)
SERVICE_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "product-ordering" / "migrations"
)
SERVICE_OUTBOX_DIR = (
    Path(__file__).resolve().parents[4] / "services" / "product-ordering" / "outbox"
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
    recorded in order. Async DDL statements return a job id so
    the wait path is exercised.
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

    expected = sorted(p.stem for p in BUNDLED_SQL_DIR.glob("*.sql"))
    assert (
        len(expected) == 42
    )  # five product_order* tables + seven async indexes + outbox + its index
    # + add-intake-routing-and-agreement: intake_routing_rule +
    # contracted_value_validation_rule + product_order_intake + their two
    # async indexes + the two intake_path constraint files (0013–0019)
    # + add-installed-base-read-and-adopt: the four installed_base ALTER
    # TABLEs (0020–0023 — no index, no async wait) + add-entity-audit-trail:
    # audit_record + its async entity index (0024/0025) + add-four-date-model:
    # expected_completion_date ALTER TABLE (0026) + its async index (0027)
    # + add-project-hierarchy-model: three plain ADD COLUMNs (0028–0030), two
    # NOT VALID constraints (0031/0032), their two async validations
    # (0033/0034) and two async indexes (0035/0036)
    # + scope-order-reads-to-assigned-customers: 0037 product_order_customer
    # table, 0038 its customer_key async index, and the two DML-only backfills
    # 0039/0040 (no DDL statement, no async wait)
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
    # 14 CREATE TABLE/INDEX statements + the four new ones (0013/0014 tables,
    # 0016/0017 async indexes) + audit_record (0024 table, 0025 async index)
    # + 0027 (add-four-date-model expected_completion_date async index)
    # + the two add-project-hierarchy-model async indexes (0035/0036);
    # 0015/0018/0019/0026 and 0028–0034 are ALTER TABLE (not counted);
    # + scope-order-reads-to-assigned-customers: 0037 CREATE TABLE and
    # 0038 CREATE INDEX ASYNC (0039/0040 are INSERT INTO backfills, not counted).
    assert len(ddl_statements) == 25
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
    # The ten async-index migrations (0006–0012 + the outbox published_at
    # index + 0016/0017 from add-intake-routing-and-agreement) each return a
    # job id that is waited on before the version is recorded — plus the 0019
    # async validate-constraint job (RC-IA-4: the intake_path CHECK validation
    # is waited on too, so a failing validation fails the migration) — plus
    # 0025 (audit_record entity index, CREATE INDEX ASYNC), 0027
    # (add-four-date-model expected_completion_date index, CREATE INDEX ASYNC)
    # and the four add-project-hierarchy-model async jobs: 0033/0034 async
    # constraint validations and 0035/0036 async indexes — plus 0038
    # (scope-order-reads-to-assigned-customers product_order_customer customer_key
    # index, CREATE INDEX ASYNC).
    assert len(waits) == 18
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


# ------------------------------------------------------------------- parity


def test_bundled_sql_is_byte_identical_to_service_migrations() -> None:
    """The bundled copies are the single source of truth's mirror.

    ``services/product-ordering/migrations/`` + ``services/product-ordering/outbox/``
    are the sources of truth; this package bundles byte-identical copies so the
    custom-resource asset is self-contained. If a migration changes, this test
    fails and the copies must be re-synced (``cp
    services/product-ordering/migrations/*.sql services/product-ordering/outbox/*.sql
    infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/sql/``).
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
        "product-ordering-migrations/src/galaxy_product_ordering_migrations/sql/ "
        "from services/product-ordering/migrations/ + services/product-ordering/outbox/"
    )
    for name, content in source.items():
        assert bundled[name] == content, f"{name} drifted from the source migrations"


# ------------------------------------------------- customer-scoping backfill SQL


def test_customer_scoping_backfill_sql_text_shape() -> None:
    """0039/0040 are static, idempotent DML-only INSERTs (task 5.4).

    Each backfill is one statement (one ``;``), carries no parameter marker
    (static SQL only), starts with the projection INSERT and relies on the
    required JSONB traversal/conflict clauses.
    """
    for name in (
        "0039_backfill_product_order_customer.sql",
        "0040_backfill_product_order_customer_revisions.sql",
    ):
        sql = (BUNDLED_SQL_DIR / name).read_text(encoding="utf-8")
        stripped = _strip_sql_comments(sql)

        assert "%" not in sql, f"{name} must not contain a parameter marker"
        assert stripped.count(";") == 1, f"{name} must hold exactly one statement"
        assert stripped.endswith(";"), f"{name} must end with the statement terminator"
        if name.startswith("0039"):
            assert stripped.startswith("INSERT INTO product_order_customer"), (
                f"{name} must start with INSERT INTO product_order_customer"
            )
        else:
            # 0040 uses non-recursive CTEs before the projection INSERT.
            assert stripped.startswith("WITH "), f"{name} must open with its CTEs"
            assert "\nINSERT INTO product_order_customer" in stripped, (
                f"{name} must insert into product_order_customer"
            )
        assert "ON CONFLICT (product_order_id, customer_key) DO NOTHING" in stripped, (
            f"{name} must be idempotent via ON CONFLICT DO NOTHING"
        )
        assert "jsonb_array_elements" in stripped, (
            f"{name} must unnest relatedParty with jsonb_array_elements"
        )
        assert "jsonb_typeof" in stripped, (
            f"{name} must guard non-array/non-object shapes with jsonb_typeof"
        )


# ------------------------------------------------------------------ handler


def test_handler_create_runs_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_product_ordering_migrations.handler as handler_mod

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
    assert response["Data"] == {"status": "migrated", "applied": 42}
    assert conn.applied == {p.stem for p in BUNDLED_SQL_DIR.glob("*.sql")}


def test_handler_update_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_product_ordering_migrations.handler as handler_mod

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
    import galaxy_product_ordering_migrations.handler as handler_mod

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
    import galaxy_product_ordering_migrations.handler as handler_mod

    def boom() -> Any:
        raise ValueError("internal detail that must not be echoed")

    monkeypatch.setattr(handler_mod, "_connect", boom)

    event = {"RequestType": "Create", "ResourceProperties": {}}
    with pytest.raises(RuntimeError) as excinfo:
        lambda_handler(event, None)

    assert "internal detail" not in str(excinfo.value)
