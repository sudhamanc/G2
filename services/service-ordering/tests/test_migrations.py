"""Migration tests for the service-ordering tables (tasks 2.1/2.2).

Three layers, per the tasks' verify criteria:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (uuid PKs via ``gen_random_uuid()``, ``text``+``CHECK`` enums,
   ``CREATE INDEX ASYNC``, jsonb never indexed, no interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing;
3. **The 12-month structural assertion (T-16/D8)** — no ``service_order*``
   migration declares a TTL or expiry column anywhere: the 12-month rule is
   structural, no component computes age.

Plus the ``service_ordering_outbox`` parity (task 2.2): the ``outbox/`` files
are derived from py-common's ``OUTBOX_DDL`` (table renamed per m-0027/D12),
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

#: The five ``service_order``-family tables the design's data model defines
#: (design §2); the sixth (``service_ordering_outbox``) lives in ``outbox/``.
EXPECTED_TABLES = {
    "service_order",
    "service_order_item",
    "decomposition_run",
    "service_order_cancellation",
    "service_order_revision",
}

#: The seven async index statements in ``migrations/`` (design §2).
EXPECTED_ASYNC_INDEXES = 7

#: The service-order states the CHECK enum must cover (design §3.1 — the full
#: 11-state set; no aging/TTL/expiry exists anywhere, D8).
EXPECTED_STATES = (
    "pending",
    "held",
    "acknowledged",
    "inProgress",
    "assessingCancellation",
    "pendingCancellation",
    "partial",
    "completed",
    "failed",
    "rejected",
    "cancelled",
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


def _table_statement(name: str) -> str:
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


def test_service_order_state_check_covers_the_full_11_state_set() -> None:
    order = _table_statement("service_order")
    lowered = " ".join(order.lower().split())
    for state in EXPECTED_STATES:
        # The enum values are case-sensitive ('inProgress'); check the raw
        # statement for the exact quoted state.
        assert f"'{state}'" in order, f"state {state!r} missing from the CHECK enum"
    assert "check (state in (" in lowered


def test_service_order_product_order_id_is_not_unique() -> None:
    """design §2/D7: ``product_order_id`` is NOT unique on ``service_order``
    (TMF641 permits multiple service orders per product order; the
    one-per-order limit lives in the ``decomposition_run`` unique key)."""
    order = _table_statement("service_order")
    lowered = " ".join(order.lower().split())
    assert "product_order_id text not null" in lowered
    assert "unique (product_order_id)" not in lowered


def test_decomposition_run_carries_the_unique_product_order_key() -> None:
    """The cross-entry idempotency guard (D5/T-15): UNIQUE(product_order_id)
    on ``decomposition_run`` + the kind/status CHECKs."""
    run = _table_statement("decomposition_run")
    lowered = " ".join(run.lower().split())
    assert "unique (product_order_id)" in lowered
    assert "check (kind in ('create', 'revision'))" in lowered
    assert "check (status in ('succeeded', 'failed'))" in lowered
    assert "failure_report jsonb" in lowered
    assert "rule_versions_used jsonb" in lowered
    assert "referenced_product_order_id text" in lowered


def test_item_traceability_columns_are_typed() -> None:
    """design §2: every filter/sort field is a typed column (DSQL rule 5 —
    jsonb is not indexable); the PONR fact columns exist."""
    item = _table_statement("service_order_item")
    lowered = " ".join(item.lower().split())
    for column in (
        "product_order_item_id text not null",
        "service_specification_id text not null",
        "site_id text",
        "rule_version_id text not null",
        "rule_version_number integer not null",
        "last_applied_revision_id text",
        "past_ponr boolean not null default false",
        "ponr_details jsonb",
        "characteristics jsonb not null default '{}'::jsonb",
    ):
        assert column in lowered, f"column {column!r} missing from service_order_item"
    assert "check (action in ('add', 'modify', 'delete', 'nochange', 'other'))" in (
        lowered
    )


def test_cancellation_task_state_check_and_ponr_report() -> None:
    cancel = _table_statement("service_order_cancellation")
    lowered = " ".join(cancel.lower().split())
    assert "check (state in ('accepted', 'inprogress', 'done'))" in lowered
    assert "ponr_report jsonb" in lowered
    assert "completion_message text" in lowered


def test_revision_unique_and_outcome_check() -> None:
    rev = _table_statement("service_order_revision")
    lowered = " ".join(rev.lower().split())
    assert "unique (service_order_id, revision_order_id)" in lowered
    assert "check (outcome in ('updated', 'reported'))" in lowered
    assert "details jsonb" in lowered


def test_foreign_keys_are_plain_references_without_cascade() -> None:
    """design §2: plain ``REFERENCES`` without ``ON DELETE CASCADE``."""
    all_sql = " ".join(_statements()).lower()
    assert "references service_order(id)" in all_sql
    assert "on delete cascade" not in all_sql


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
        for jsonb_col in (
            "order_payload",
            "characteristics",
            "ponr_details",
            "ponr_report",
            "failure_report",
            "rule_versions_used",
            "details",
        ):
            assert jsonb_col not in lowered, f"{jsonb_col} must never be indexed"


def test_the_seven_async_indexes_match_the_design() -> None:
    """design §2: the seven async indexes (one file each)."""
    indexed = set()
    for stmt in _statements():
        if stmt.lower().startswith("create index async"):
            # "CREATE INDEX ASYNC <name> ON <table> (<col>);"
            match = re.search(r"ON (\w+) \((\w+)\)", stmt, re.IGNORECASE)
            assert match, stmt
            indexed.add((match.group(1), match.group(2)))
    assert indexed == {
        ("service_order", "state"),
        ("service_order", "product_order_id"),
        ("service_order", "created_at"),
        ("service_order_item", "service_order_id"),
        ("service_order_item", "product_order_item_id"),
        ("service_order_cancellation", "service_order_id"),
        ("service_order_revision", "revision_order_id"),
    }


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
# 2. The 12-month structural assertion (task 2.1 verify; T-16/D8)
# --------------------------------------------------------------------------


def test_no_ttl_or_expiry_column_in_any_migration() -> None:
    """The 12-month rule is structural: no ``service_order*`` migration
    declares a TTL, expiry, aging or closure column anywhere (D8)."""
    forbidden = re.compile(
        r"\b(ttl|expires?|expiry|expired_at|expire_at|aged_out|closed_at|"
        r"closes_at|retention|purge)\w*\b",
        re.IGNORECASE,
    )
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        match = forbidden.search(body)
        assert match is None, (
            f"{path.name}: TTL/expiry-like column {match.group(0)!r} — the "
            "12-month rule is structural (D8); no migration may age orders out"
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
        if sql.strip().lower().startswith(("create ", "insert into service"))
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
# 4. service_ordering_outbox parity with py-common's OUTBOX_DDL (task 2.2)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement with
    the table renamed ``outbox`` → ``service_ordering_outbox`` — statement for
    statement, so the custom resource's bundled copy stays faithful to
    py-common's contract (the ``product_ordering_outbox`` precedent)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "service_ordering_outbox")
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
    expected = altered.replace("outbox", "service_ordering_outbox")
    body = _strip_comments(files[0].read_text(encoding="utf-8"))
    assert body != expected, "the parity comparison must detect an altered statement"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"
        assert body.endswith(";")
