"""Migration tests for the event-hub tables (task 2.1).

Two layers, per the task's verify criterion:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (uuid PKs via ``gen_random_uuid()``, ``text``+``CHECK`` enums,
   ``CREATE INDEX ASYNC``, ``query_json`` never indexed, no f-string
   interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing.

Plus the ``demo_outbox`` parity: the ``outbox/`` files are derived from
``py-common``'s ``OUTBOX_DDL`` (table renamed per D9), statement for
statement — the migration custom resource bundles them (identity-stack
pattern).
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"

#: The three tables the design's data model defines (design §Data model).
EXPECTED_TABLES = {"event_subscription", "event_redrive_audit", "event_sweep_state"}

#: The four async index statements (three in the design's 0003..0005 block
#: plus the event_sweep_state quarantine index — one DDL per file) and the
#: one-active-per-consumer UNIQUE index (0008, rc-3 / board m-0040).
EXPECTED_ASYNC_INDEXES = 5


def _migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def _strip_comments(sql: str) -> str:
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return "\n".join(lines).strip()


def _statements() -> list[str]:
    """Every migration statement (comment-stripped, semicolon included)."""
    out: list[str] = []
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.endswith(";"), f"{path.name}: statement must end with ';'"
        out.append(body)
    return out


# --------------------------------------------------------------------------
# 1. SQL-parse checks
# --------------------------------------------------------------------------


def test_migration_files_match_the_runner_pattern() -> None:
    pattern = re.compile(r"^\d{4}_.+\.sql$")
    files = _migration_files()
    assert files, "no migration files found"
    for path in files:
        assert pattern.match(path.name), f"{path.name} does not match NNNN_<name>.sql"


def test_each_file_is_exactly_one_statement() -> None:
    """DSQL rule 9: one DDL statement per file (the runner commits one
    transaction per file, so two statements would be two DDLs in one
    transaction)."""
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"


def test_no_migration_builds_sql_with_interpolation() -> None:
    """No f-string/format markers: migrations are static DDL (the task's
    verify criterion). ``'{}'::jsonb`` is a static literal (no identifier
    inside the braces), so the check targets ``{identifier`` shapes only."""
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert not re.search(r"\{[A-Za-z_]", body), (
            f"{path.name}: interpolation marker found — SQL must be static"
        )
        assert "%s" not in body and "%" not in body, (
            f"{path.name}: parameter markers do not belong in DDL"
        )


def test_all_design_tables_are_created() -> None:
    created: set[str] = set()
    for stmt in _statements():
        lowered = stmt.lower()
        if lowered.startswith("create table "):
            # CREATE TABLE <name> (
            name = stmt.split("(", 1)[0].split()[2].strip()
            created.add(name)
    assert created == EXPECTED_TABLES


def test_every_index_is_async_and_never_touches_jsonb() -> None:
    """DSQL rule 6: CREATE INDEX ASYNC / CREATE UNIQUE INDEX ASYNC; rule 5:
    never index jsonb — ``query_json`` and ``payload`` are opaque and never
    filtered."""
    index_statements = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(("create index", "create unique index"))
    ]
    assert len(index_statements) == EXPECTED_ASYNC_INDEXES
    for stmt in index_statements:
        lowered = stmt.lower()
        assert lowered.startswith(
            ("create index async", "create unique index async")
        ), stmt
        assert "query_json" not in lowered, "query_json must never be indexed"
        assert "payload" not in lowered, "jsonb payload must never be indexed"


def test_one_active_per_consumer_guard_index() -> None:
    """rc-3 / board m-0040: the guard column + UNIQUE async index enforce
    one-active-per-consumer at the DB level (NULL-distinct: retired rows
    carry NULL and never collide)."""
    statements = _statements()
    subscription = next(
        stmt
        for stmt in statements
        if stmt.lower().startswith("create table event_subscription ")
    )
    assert "active_consumer_guard text" in subscription.lower(), (
        "event_subscription needs the active_consumer_guard column"
    )
    unique = [
        stmt for stmt in statements if stmt.lower().startswith("create unique index")
    ]
    assert len(unique) == 1
    assert "uk_event_subscription_active_consumer" in unique[0].lower()
    assert "active_consumer_guard" in unique[0].lower()


def test_dsql_unsupported_syntax_absent() -> None:
    all_sql = " ".join(_statements()).lower()
    assert "create type" not in all_sql  # enums are text + CHECK
    assert "truncate" not in all_sql
    assert "temporary" not in all_sql  # no temp tables
    assert "create extension" not in all_sql


def test_enums_are_text_with_check_constraints() -> None:
    statements = _statements()
    subscription = next(
        stmt
        for stmt in statements
        if stmt.lower().startswith("create table event_subscription ")
    )
    assert re.search(r"state\s+text\b", subscription), (
        "event_subscription.state must be a text column"
    )
    assert "check (state in ('active', 'retired'))" in subscription.lower()

    audit = next(
        stmt
        for stmt in statements
        if stmt.lower().startswith("create table event_redrive_audit ")
    )
    assert re.search(r"outcome\s+text\b", audit)
    assert "check (outcome in ('redriven', 'failed'))" in audit.lower()


def test_uuid_primary_keys_use_gen_random_uuid() -> None:
    for stmt in _statements():
        if (
            stmt.lower().startswith("create table ")
            and "event_sweep_state" not in stmt.split("(", 1)[0]
        ):
            assert "uuid primary key default gen_random_uuid()" in stmt.lower(), stmt
    # event_sweep_state has a composite PK (outbox_table, row_id) — typed
    # columns, no generated key (design › event_sweep_state DDL).
    sweep = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table event_sweep_state ")
    )
    assert "primary key (outbox_table, row_id)" in sweep.lower()


def test_filter_and_sort_fields_are_typed_columns() -> None:
    """Every filtered/sorted field is a typed column (design §Data model)."""
    statements = " ".join(_statements()).lower()
    assert "state           text not null" in statements
    assert "consumer_id     text not null" in statements
    assert "created_at      timestamptz not null" in statements
    assert "created_at     timestamptz not null" in statements  # audit table


# --------------------------------------------------------------------------
# 2. Idempotent application through galaxy_common.db.migrate
# --------------------------------------------------------------------------


def test_migrate_applies_all_migrations_exactly_once() -> None:
    conn = FakeExecutor(
        index_job_ids=[f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    )
    applied = migrate(conn, MIGRATIONS_DIR)
    assert len(applied) == len(_migration_files())
    # Every async index job was waited on (the runner blocks on sys.wait_for_job).
    assert len(conn.waited_jobs) == EXPECTED_ASYNC_INDEXES
    # Nothing was rolled back: every statement committed.
    assert conn.rolled_back == []


def test_migrate_rerun_is_a_noop() -> None:
    conn = FakeExecutor(
        index_job_ids=[f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    )
    migrate(conn, MIGRATIONS_DIR)
    executed_after_first = len(conn.executed)
    applied = migrate(conn, MIGRATIONS_DIR)
    assert applied == []
    # The re-run only touches the bookkeeping table — no hub DDL or DML is
    # re-executed.
    ddl = [
        sql
        for sql, _ in conn.executed[executed_after_first:]
        if sql.strip().lower().startswith(("create ", "insert into event"))
        and "schema_migrations" not in sql
    ]
    assert ddl == []


def test_migrations_are_applied_in_version_order() -> None:
    conn = FakeExecutor(
        index_job_ids=[f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    )
    migrate(conn, MIGRATIONS_DIR)
    inserts = [
        params[0]
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO schema_migrations") and params
    ]
    assert inserts == sorted(inserts), "versions must be recorded in file order"
    assert len(inserts) == len(_migration_files())


# --------------------------------------------------------------------------
# 3. demo_outbox parity with py-common's OUTBOX_DDL (D9)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement
    with the table renamed ``outbox`` → ``demo_outbox`` (D9: component-
    prefixed outbox tables) — statement for statement, so the custom
    resource's bundled copy stays faithful to py-common's contract."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "demo_outbox")
        assert body == expected, f"{path.name} drifted from OUTBOX_DDL"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"
        assert body.endswith(";")
