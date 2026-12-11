"""Migration tests for the billing-bridge tables (tasks 2.1/2.2).

Three layers, per the tasks' verify criteria:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (uuid PKs via ``gen_random_uuid()``, ``text``+``CHECK`` enums,
   ``CREATE INDEX ASYNC``, jsonb never indexed, no interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing;
3. **The audit-relevant structural assertion (task 2.1 verify)** — no
   ``billing_*`` migration declares a TTL or expiry column anywhere
   (instructions are audit-relevant), and the ``billing_state`` grain is
   NOT NULL-unique.

Plus the ``billing_bridge_outbox`` parity (task 2.2): the ``outbox/`` files
are derived from py-common's ``OUTBOX_DDL`` (table renamed per m-0027),
statement for statement — the migration custom resource bundles them.
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"

#: The three ``billing_``-prefixed tables the design's data model defines
#: (design §2); the fourth (``billing_bridge_outbox``) lives in ``outbox/``.
EXPECTED_TABLES = {
    "billing_instruction",
    "billing_state",
    "billing_fallout",
}

#: The ten async index statements in ``migrations/`` (design §2).
EXPECTED_ASYNC_INDEXES = 10

#: The instruction states the CHECK enum must cover (design §3.1).
EXPECTED_STATES = ("accepted", "sent", "confirmed", "failed", "cancelled")

#: The billing-state values the CHECK enum must cover (design §2).
EXPECTED_BILLING_STATES = (
    "not-billable",
    "pending",
    "active",
    "stopped",
    "failed",
)


def _migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def _strip_comments(sql: str) -> str:
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return "\n".join(lines).strip()


def _statements() -> list[str]:
    out: list[str] = []
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.endswith(";"), f"{path.name}: statement must end with ';'"
        out.append(body)
    return out


def _table_stmt(name: str) -> str:
    return next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(f"create table {name} ")
    )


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
    """DSQL rule 9: one DDL statement per file."""
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"


def test_no_migration_builds_sql_with_interpolation() -> None:
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert not re.search(r"\{[A-Za-z_]", body), (
            f"{path.name}: interpolation marker found — SQL must be static"
        )
        assert "%" not in body, f"{path.name}: parameter markers in DDL"


def test_all_design_tables_are_created() -> None:
    created: set[str] = set()
    for stmt in _statements():
        if stmt.lower().startswith("create table "):
            name = stmt.split("(", 1)[0].split()[2].strip()
            created.add(name)
    assert created == EXPECTED_TABLES


def test_instruction_idempotency_key_is_unique_and_not_null() -> None:
    """The cross-entry guard (D3): UNIQUE(idempotency_key), NOT NULL — every
    instruction carries one (the async entry requires the attribute)."""
    instruction = _table_stmt("billing_instruction")
    lowered = " ".join(instruction.lower().split())
    assert "unique (idempotency_key)" in lowered
    column_line = next(
        line
        for line in instruction.splitlines()
        if line.strip().startswith("idempotency_key")
    )
    assert "not null" in column_line.lower()


def test_instruction_state_and_kind_checks() -> None:
    instruction = _table_stmt("billing_instruction")
    lowered = " ".join(instruction.lower().split())
    assert "check (kind in ('charge-start','charge-stop'))" in lowered
    assert "check (state in" in lowered
    for state in EXPECTED_STATES:
        assert f"'{state}'" in instruction, (
            f"state {state!r} missing from the CHECK enum"
        )


def test_billing_state_grain_is_not_null_unique() -> None:
    """The grain (order_id, order_item_id) is NOT NULL-unique (design §2);
    no FK anywhere (in_flight_instruction_id is a logical reference)."""
    state = _table_stmt("billing_state")
    lowered = " ".join(state.lower().split())
    assert "unique (order_id, order_item_id)" in lowered
    assert "references" not in lowered
    for column in ("order_id", "order_item_id"):
        line = next(
            line for line in state.splitlines() if line.strip().startswith(column)
        )
        assert "not null" in line.lower(), f"{column} must be NOT NULL"


def test_billing_state_check_covers_the_full_value_set() -> None:
    state = _table_stmt("billing_state")
    assert "check (state in" in " ".join(state.lower().split())
    for value in EXPECTED_BILLING_STATES:
        assert f"'{value}'" in state, f"state {value!r} missing from the CHECK enum"


def test_fallout_state_check() -> None:
    fallout = _table_stmt("billing_fallout")
    lowered = " ".join(fallout.lower().split())
    assert "check (state in ('open','resolved'))" in lowered


def test_every_index_is_async_and_never_touches_jsonb() -> None:
    index_statements = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(("create index", "create unique index"))
    ]
    assert len(index_statements) == EXPECTED_ASYNC_INDEXES
    for stmt in index_statements:
        lowered = " ".join(stmt.lower().split())
        assert lowered.startswith("create index async"), stmt
        assert "jsonb" not in lowered, "jsonb must never be indexed"


def test_sweeper_scan_index_exists() -> None:
    """The sweeper's (state, confirm_by) scan index (design §2/§7)."""
    stmts = [stmt for stmt in _statements() if stmt.lower().startswith("create index")]
    assert any(
        "billing_instruction (state, confirm_by)" in " ".join(stmt.lower().split())
        for stmt in stmts
    )


def test_dsql_unsupported_syntax_absent() -> None:
    all_sql = " ".join(_statements()).lower()
    assert "create type" not in all_sql  # enums are text + CHECK
    assert "truncate" not in all_sql
    assert "temporary" not in all_sql
    assert "create extension" not in all_sql


def test_uuid_primary_keys_use_gen_random_uuid() -> None:
    for stmt in _statements():
        if stmt.lower().startswith("create table "):
            assert "uuid primary key default gen_random_uuid()" in stmt.lower(), stmt


# --------------------------------------------------------------------------
# 2. The audit-relevant structural assertion (task 2.1 verify)
# --------------------------------------------------------------------------


def test_no_ttl_or_expiry_column_in_any_migration() -> None:
    """Instructions are audit-relevant: no ``billing_*`` migration declares
    a TTL, expiry, aging or retention column anywhere (design §2)."""
    forbidden = re.compile(
        r"\b(ttl|expires?|expiry|expired_at|expire_at|aged_out|retention|purge)\w*\b",
        re.IGNORECASE,
    )
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        match = forbidden.search(body)
        assert match is None, (
            f"{path.name}: TTL/expiry-like column {match.group(0)!r} — "
            "instructions are audit-relevant; no migration may age them out"
        )


def test_no_ttl_or_expiry_column_in_the_outbox_files() -> None:
    forbidden = re.compile(
        r"\b(ttl|expires?|expiry|aged_out|retention|purge)\w*\b", re.IGNORECASE
    )
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        match = forbidden.search(body)
        assert match is None, f"{path.name}: TTL/expiry-like column found"


# --------------------------------------------------------------------------
# 3. Idempotent application through galaxy_common.db.migrate
# --------------------------------------------------------------------------


def test_migrate_applies_all_migrations_exactly_once() -> None:
    conn = FakeExecutor(
        index_job_ids=[f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    )
    applied = migrate(conn, MIGRATIONS_DIR)
    assert len(applied) == len(_migration_files())
    assert len(conn.waited_jobs) == EXPECTED_ASYNC_INDEXES
    assert conn.rolled_back == []


def test_migrate_rerun_is_a_noop() -> None:
    conn = FakeExecutor(
        index_job_ids=[f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    )
    migrate(conn, MIGRATIONS_DIR)
    executed_after_first = len(conn.executed)
    applied = migrate(conn, MIGRATIONS_DIR)
    assert applied == []
    ddl = [
        sql
        for sql, _ in conn.executed[executed_after_first:]
        if sql.strip().lower().startswith(("create ", "insert into billing"))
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
# 4. billing_bridge_outbox parity with py-common's OUTBOX_DDL (task 2.2)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement with
    the table renamed ``outbox`` → ``billing_bridge_outbox`` — statement for
    statement, so the custom resource's bundled copy stays faithful to
    py-common's contract (the ``inventory_sync_outbox`` precedent)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "billing_bridge_outbox")
        assert body == expected, f"{path.name} drifted from OUTBOX_DDL"


def test_outbox_parity_test_fails_when_a_statement_is_altered() -> None:
    """The parity test is a real guard: altering one derived statement makes
    the comparison fail (task 2.2 verify — "fails when a statement is
    altered")."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    ddl = OUTBOX_DDL[0]
    altered = ddl.replace(
        "published_at timestamptz", "published_at timestamptz NOT NULL"
    )
    expected = altered.replace("outbox", "billing_bridge_outbox")
    body = _strip_comments(files[0].read_text(encoding="utf-8"))
    assert body != expected, "the parity comparison must detect an altered statement"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"
        assert body.endswith(";")
