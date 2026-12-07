"""Migration tests for the party-account tables (task 2.1).

Layers, per the task's verify criteria:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (``text`` + ``CHECK`` enums, no ``CREATE TYPE``, ``CREATE INDEX
   ASYNC``, jsonb never indexed, no interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing;
3. **The ``party_account_outbox`` parity** — the ``outbox/`` files are derived
   from py-common's ``OUTBOX_DDL`` (table renamed per m-0027/D9), statement
   for statement (the ``product_catalog_outbox`` / ``product_ordering_outbox``
   precedent).
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"

#: The five ``party_``-prefixed tables the design's data model defines
#: (design §2); the sixth (``party_account_outbox``) lives in ``outbox/``.
EXPECTED_TABLES = {
    "party_customer",
    "party_role",
    "party_account",
    "party_interaction",
    "party_sync_run",
}

#: The eight async index statements in ``migrations/`` (design §2).
EXPECTED_ASYNC_INDEXES = 8

#: The interaction types the CHECK enum must cover (contract ›
#: PartyInteraction.type).
EXPECTED_INTERACTION_TYPES = (
    "query",
    "appointmentRequest",
    "note",
    "call",
    "email",
    "meeting",
    "other",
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


def test_no_create_type_and_no_truncate() -> None:
    """DSQL has no CREATE TYPE and no TRUNCATE (AGENTS.md §8.4)."""
    for stmt in _statements():
        lowered = stmt.lower()
        assert not lowered.startswith("create type"), "CREATE TYPE is unsupported"
        assert not lowered.startswith("truncate"), "TRUNCATE is unsupported"


def test_all_design_tables_are_created() -> None:
    created: set[str] = set()
    for stmt in _statements():
        if stmt.lower().startswith("create table "):
            name = stmt.split("(", 1)[0].split()[2].strip()
            created.add(name)
    assert created == EXPECTED_TABLES


def test_projection_tables_carry_the_natural_key_unique_constraint() -> None:
    """UNIQUE(system_of_record, external_id) per projection table (design §2)."""
    for table in ("party_customer", "party_role", "party_account"):
        stmt = next(
            s
            for s in _statements()
            if s.lower().startswith(f"create table {table} ")
        )
        assert "UNIQUE (system_of_record, external_id)" in stmt, (
            f"{table}: missing UNIQUE (system_of_record, external_id)"
        )


def test_interaction_type_check_covers_the_full_enum() -> None:
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table party_interaction ")
    )
    for interaction_type in EXPECTED_INTERACTION_TYPES:
        assert f"'{interaction_type}'" in stmt, (
            f"interaction type {interaction_type!r} missing from the CHECK enum"
        )


def test_sync_run_status_check_covers_the_full_enum() -> None:
    stmt = next(
        s for s in _statements() if s.lower().startswith("create table party_sync_run ")
    )
    for status in ("running", "completed", "failed"):
        assert f"'{status}'" in stmt, f"sync-run status {status!r} missing"
    for trigger in ("scheduled", "onDemand"):
        assert f"'{trigger}'" in stmt, f"sync trigger {trigger!r} missing"


def test_jsonb_columns_are_never_indexed() -> None:
    """DSQL rule 5: jsonb columns are not indexable (design §2)."""
    for stmt in _statements():
        if stmt.lower().startswith("create index async"):
            assert "jsonb" not in stmt.lower()
            assert "attributes" not in stmt.lower()
            assert "counts" not in stmt.lower()


def test_the_eight_async_indexes_exist() -> None:
    indexes = [
        s for s in _statements() if s.lower().startswith("create index async")
    ]
    assert len(indexes) == EXPECTED_ASYNC_INDEXES
    indexed = " ".join(" ".join(indexes).lower().split())
    for column in (
        "party_customer (external_id)",
        "party_role (external_id)",
        "party_role (customer_external_id)",
        "party_account (external_id)",
        "party_account (customer_external_id)",
        "party_interaction (party_external_id)",
        "party_interaction (order_id)",
        "party_sync_run (started_at)",
    ):
        assert column in indexed, f"missing async index on {column}"


# --------------------------------------------------------------------------
# 2. Idempotent application through the migration runner
# --------------------------------------------------------------------------


def test_migrate_applies_every_migration_once_and_waits_for_index_jobs() -> None:
    files = _migration_files()
    index_jobs = [f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    conn = FakeExecutor(index_job_ids=list(index_jobs))
    applied = migrate(conn, MIGRATIONS_DIR)
    assert applied == [path.stem for path in files]
    # Every async index job was waited on (the runner never returns a
    # half-built index).
    assert conn.waited_jobs == index_jobs
    # A re-run applies nothing (idempotent via the schema_migrations ledger).
    assert migrate(conn, MIGRATIONS_DIR) == []


# --------------------------------------------------------------------------
# 3. party_account_outbox parity with py-common's OUTBOX_DDL (task 2.1)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement with
    the table renamed ``outbox`` → ``party_account_outbox`` — statement for
    statement, so the custom resource's bundled copy stays faithful to
    py-common's contract (the ``product_ordering_outbox`` precedent)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "party_account_outbox")
        assert body == expected, f"{path.name} drifted from OUTBOX_DDL"


def test_outbox_parity_test_fails_when_a_statement_is_altered() -> None:
    """The parity test is a real guard: altering one derived statement makes
    the comparison fail (task 2.1 verify)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    ddl = OUTBOX_DDL[0]
    altered = ddl.replace(
        "published_at timestamptz", "published_at timestamptz NOT NULL"
    )
    expected = altered.replace("outbox", "party_account_outbox")
    body = _strip_comments(files[0].read_text(encoding="utf-8"))
    assert body != expected, "the parity comparison must detect an altered statement"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"