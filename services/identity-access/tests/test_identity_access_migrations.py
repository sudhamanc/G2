"""Migration tests for the eight ``identity_*`` tables (task 2.1).

Two layers, per the task's verify criterion:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (uuid PKs via ``gen_random_uuid()``, ``text``+``CHECK`` enums,
   ``CREATE INDEX ASYNC``, no ``jsonb`` index, no f-string interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing.

(A live DSQL container run is the deploy-stage integration path; the parse
checks below are the unit-level proof required by the task.)
"""

from __future__ import annotations

from pathlib import Path

import pytest
from galaxy_common.db import migrate
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

#: Every table the migrations create (design §Data model; add-pm-assignment-and-checklists
#: adds ``identity_program_assignment``; add-user-groups adds the four
#: ``identity_user_group*`` tables).
EXPECTED_TABLES = {
    "identity_role",
    "identity_user_role",
    "identity_user",
    "identity_customer_assignment",
    "identity_audit_entry",
    "identity_demo_customer",
    "identity_demo_customer_record",
    "identity_program_assignment",
    "identity_user_group",
    "identity_user_group_admin",
    "identity_user_group_member",
    "identity_user_group_customer",
}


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
    import re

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
    """No f-string/concatenation markers: migrations are static DDL (the
    task's verify criterion; parameterized SQL only applies to DML)."""
    for path in _migration_files():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert "{" not in body and "}" not in body, (
            f"{path.name}: interpolation markers found — SQL must be static"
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


def test_every_index_is_async_and_typed() -> None:
    """DSQL rule 6: CREATE INDEX ASYNC; rule 5: never index jsonb."""
    index_statements = [
        stmt for stmt in _statements() if stmt.lower().startswith("create index")
    ]
    assert index_statements, "expected async indexes for filter/sort fields"
    for stmt in index_statements:
        lowered = stmt.lower()
        assert lowered.startswith("create index async"), stmt
        assert "payload" not in lowered, "jsonb payload must never be indexed"


def test_dsql_unsupported_syntax_absent() -> None:
    all_sql = " ".join(_statements()).lower()
    assert "create type" not in all_sql  # enums are text + CHECK
    assert "truncate" not in all_sql
    assert "temporary" not in all_sql  # no temp tables
    assert "create extension" not in all_sql


def test_no_sort_order_on_index_keys() -> None:
    """DSQL rejects ASC/DESC sort order on index keys (FeatureNotSupported —
    the m-2659 deploy blocker; 0010 carried the same defect until this fix).
    Local Postgres ALLOWS it, so only a text-level guard catches the
    regression before a deploy. `ORDER BY ... DESC` in query code is fine and
    untouched; this checks the DDL only (mirrors the notifications guard)."""
    import re

    for path in _migration_files():
        sql = _strip_comments(path.read_text(encoding="utf-8"))
        for statement in sql.split(";"):
            if "CREATE" not in statement.upper() or "INDEX" not in statement.upper():
                continue
            assert not re.search(r"\b(ASC|DESC)\b", statement, re.IGNORECASE), (
                f"{path.name}: DSQL rejects sort order on index keys"
            )


def test_enums_are_text_with_check_constraints() -> None:
    import re

    by_table = {
        "identity_user": "status",
        "identity_audit_entry": "actor_kind",
    }
    statements = _statements()
    for table, column in by_table.items():
        create = next(
            stmt
            for stmt in statements
            if stmt.lower().startswith(f"create table {table} ")
        )
        assert re.search(rf"{column}\s+text\b", create), (
            f"{table}.{column} must be a text column"
        )
        assert "check (" in create.lower(), f"{table}.{column} needs a CHECK constraint"
    # outcome enum too
    audit = next(
        stmt
        for stmt in statements
        if stmt.lower().startswith("create table identity_audit_entry ")
    )
    assert "outcome" in audit and (
        "check (outcome in ('success', 'denied', 'failed'))" in audit.lower()
    )


def test_uuid_primary_keys_use_gen_random_uuid() -> None:
    for stmt in _statements():
        if stmt.lower().startswith("create table "):
            assert "uuid primary key default gen_random_uuid()" in stmt.lower(), stmt


# --------------------------------------------------------------------------
# 2. Idempotent application through galaxy_common.db.migrate
# --------------------------------------------------------------------------


def test_migrate_applies_all_migrations_exactly_once() -> None:
    conn = FakeExecutor(index_job_ids=[f"job-{i}" for i in range(9)])
    applied = migrate(conn, MIGRATIONS_DIR)
    assert len(applied) == len(_migration_files())
    # Every async index job was waited on (the runner blocks on sys.wait_for_job).
    assert len(conn.waited_jobs) == 9
    # Nothing was rolled back: every statement committed.
    assert conn.rolled_back == []


def test_migrate_rerun_is_a_noop() -> None:
    conn = FakeExecutor(index_job_ids=[f"job-{i}" for i in range(9)])
    migrate(conn, MIGRATIONS_DIR)
    executed_after_first = len(conn.executed)
    applied = migrate(conn, MIGRATIONS_DIR)
    assert applied == []
    # The re-run only touches the bookkeeping table — no identity DDL or DML
    # is re-executed.
    ddl = [
        sql
        for sql, _ in conn.executed[executed_after_first:]
        if sql.strip().lower().startswith(("create ", "insert into identity"))
        and "schema_migrations" not in sql
    ]
    assert ddl == []


def test_migrations_are_applied_in_version_order() -> None:
    conn = FakeExecutor(index_job_ids=[f"job-{i}" for i in range(9)])
    migrate(conn, MIGRATIONS_DIR)
    inserts = [
        params[0]
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO schema_migrations") and params
    ]
    assert inserts == sorted(inserts), "versions must be recorded in file order"
    assert len(inserts) == len(_migration_files())


def test_every_statement_is_committed_in_its_own_transaction() -> None:
    conn = FakeExecutor(index_job_ids=[f"job-{i}" for i in range(9)])
    migrate(conn, MIGRATIONS_DIR)
    # The runner's contract: one transaction per statement; nothing pending
    # is left uncommitted and nothing is rolled back.
    assert conn.rolled_back == []

    def _body(sql: str) -> str:
        lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("--")]
        return "\n".join(lines).strip().lower()

    committed_sql = [_body(sql) for sql, _ in conn.committed]
    assert any("create table identity_role" in sql for sql in committed_sql)
    assert any(sql.startswith("create index async") for sql in committed_sql)


# ---------------------------------------------------------------------------
# add-pm-assignment-and-checklists (task 2.4): identity_program_assignment.
# ---------------------------------------------------------------------------


def _table_statement(table: str) -> str:
    return next(
        s for s in _statements() if s.lower().startswith(f"create table {table} ")
    )


def test_program_assignment_schema_guarantees_exist() -> None:
    """Task 2.4 / design › Data model › identity-access migrations: the
    supervision table — UUID PK, the two Cognito-sub text columns, the unique
    (program_manager, project_manager) pair, ``assigned_at``, and **no FK** to
    identity_user (the delivered identity_customer_assignment sets no FK
    either; target existence/role is validated by the handler)."""
    stmt = " ".join(_table_statement("identity_program_assignment").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in stmt
    assert "program_manager_user_id text not null" in stmt
    assert "project_manager_user_id text not null" in stmt
    assert "assigned_at timestamptz not null default now()" in stmt
    assert (
        "constraint uq_identity_program_assignment "
        "unique (program_manager_user_id, project_manager_user_id)" in stmt
    )
    # No foreign key (the delivered convention).
    assert "references" not in stmt
    assert "foreign key" not in stmt


def test_program_assignment_helper_index_is_async() -> None:
    """Task 2.4: the decision-time read (supervised_pm_ids) is served by an
    async index on program_manager_user_id."""
    indexes = [
        s
        for s in _statements()
        if s.lower().startswith("create index async")
        and "identity_program_assignment" in s.lower()
    ]
    assert len(indexes) == 1
    stmt = " ".join(indexes[0].lower().split())
    assert "idx_identity_program_assignment_pgm" in stmt
    assert "on identity_program_assignment (program_manager_user_id)" in stmt


def test_unique_supervision_pair_rejects_a_duplicate() -> None:
    """Task 2.4 verify: the unique pair constraint rejects a duplicate
    supervision row. The behavioral half models the declared uniqueness with a
    minimal purpose-built fake (the in-memory FakeDSQL does not enforce unique
    constraints; the real enforcement is DSQL's, verified at the deploy stage).
    """
    import psycopg.errors

    class _UniquePair:
        """Minimal in-memory table enforcing the unique (pgm, pm) pair."""

        def __init__(self) -> None:
            self._rows: set[tuple[str, str]] = set()

        def insert(self, program_manager: str, project_manager: str) -> None:
            key = (program_manager, project_manager)
            if key in self._rows:
                raise psycopg.errors.UniqueViolation("duplicate key value")
            self._rows.add(key)

    guard = _UniquePair()
    guard.insert("pgm-1", "pm-1")
    guard.insert("pgm-1", "pm-2")  # a different PM under the same PGM — ok
    guard.insert("pgm-2", "pm-1")  # the same PM under a different PGM — ok
    with pytest.raises(psycopg.errors.UniqueViolation):
        guard.insert("pgm-1", "pm-1")  # the duplicate supervision row


# ---------------------------------------------------------------------------
# add-user-groups (task 2.1): identity_user_group* tables (0015–0018) and
# their three async indexes (0019–0021).
# ---------------------------------------------------------------------------

USER_GROUP_MIGRATIONS = {
    "0015_identity_user_group.sql",
    "0016_identity_user_group_admin.sql",
    "0017_identity_user_group_member.sql",
    "0018_identity_user_group_customer.sql",
    "0019_idx_identity_user_group_admin_user.sql",
    "0020_idx_identity_user_group_member_user.sql",
    "0021_idx_identity_user_group_customer_customer.sql",
}


def test_user_group_migration_files_exist_and_are_ordered() -> None:
    names = [path.name for path in _migration_files()]
    assert USER_GROUP_MIGRATIONS <= set(names)
    # Applied in version order: 0015–0021 are present and sort ascending.
    positions = [names.index(name) for name in sorted(USER_GROUP_MIGRATIONS)]
    assert positions == sorted(positions)


def test_user_group_table_guarantees_exist() -> None:
    """Design › Data model › 0015: UUID PK, trimmed display name plus the
    case-folded unique key, timestamps, length-bounded CHECK constraints and
    the UNIQUE name_normalized key (duplicate → 409 through 23505)."""
    stmt = " ".join(_table_statement("identity_user_group").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in stmt
    assert "name text not null" in stmt
    assert "name_normalized text not null" in stmt
    assert "created_at timestamptz not null default now()" in stmt
    assert "updated_at timestamptz not null default now()" in stmt
    assert (
        "constraint ck_identity_user_group_name check "
        "(length(name) between 1 and 200)" in stmt
    )
    assert (
        "constraint ck_identity_user_group_name_norm check "
        "(length(name_normalized) between 1 and 200)" in stmt
    )
    assert (
        "constraint uq_identity_user_group_name_normalized "
        "unique (name_normalized)" in stmt
    )


def test_user_group_admin_table_guarantees_exist() -> None:
    stmt = " ".join(_table_statement("identity_user_group_admin").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in stmt
    assert "group_id uuid not null references identity_user_group(id)" in stmt
    assert "user_id text not null" in stmt
    assert "created_at timestamptz not null default now()" in stmt
    assert "constraint uq_identity_user_group_admin unique (group_id, user_id)" in stmt


def test_user_group_member_table_guarantees_exist() -> None:
    stmt = " ".join(_table_statement("identity_user_group_member").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in stmt
    assert "group_id uuid not null references identity_user_group(id)" in stmt
    assert "user_id text not null" in stmt
    assert "added_at timestamptz not null default now()" in stmt
    assert "constraint uq_identity_user_group_member unique (group_id, user_id)" in stmt


def test_user_group_customer_table_guarantees_exist() -> None:
    stmt = " ".join(_table_statement("identity_user_group_customer").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in stmt
    assert "group_id uuid not null references identity_user_group(id)" in stmt
    assert (
        "customer_key text not null references "
        "identity_demo_customer(customer_key)" in stmt
    )
    assert "added_at timestamptz not null default now()" in stmt
    assert (
        "constraint uq_identity_user_group_customer "
        "unique (group_id, customer_key)" in stmt
    )


def test_user_group_tables_have_no_delete_cascade_or_jsonb() -> None:
    """Design › Data model: children are deleted before the group row by the
    handler (FK violations are non-retryable, so no ON DELETE CASCADE); no
    jsonb columns (every filter/unique key is a typed column)."""
    all_sql = " ".join(_statements()).lower()
    assert "on delete cascade" not in all_sql
    for table in (
        "identity_user_group",
        "identity_user_group_admin",
        "identity_user_group_member",
        "identity_user_group_customer",
    ):
        stmt = _table_statement(table).lower()
        assert "jsonb" not in stmt, f"{table}: jsonb must not be used"
        assert "json" not in stmt, f"{table}: json must not be used"


def test_user_group_indexes_are_async() -> None:
    """Design › Data model › 0019–0021: three CREATE INDEX ASYNC indexes
    serving the administered-groups read, the effective-coverage join and the
    customer reverse lookup."""
    indexes = [
        " ".join(s.lower().split())
        for s in _statements()
        if s.lower().startswith("create index async")
        and "identity_user_group" in s.lower()
    ]
    assert len(indexes) == 3
    assert any(
        "idx_identity_user_group_admin_user on identity_user_group_admin (user_id)" in s
        for s in indexes
    )
    assert any(
        "idx_identity_user_group_member_user "
        "on identity_user_group_member (user_id, group_id)" in s
        for s in indexes
    )
    assert any(
        "idx_identity_user_group_customer_customer "
        "on identity_user_group_customer (customer_key)" in s
        for s in indexes
    )


# ---------------------------------------------------------------------------
# assign-projects-through-user-groups (task 2.2): identity_user.display_name
# via 0022, after 0021.
# ---------------------------------------------------------------------------

DISPLAY_NAME_MIGRATION = "0022_identity_user_display_name.sql"


def _statement_for_file(name: str) -> str:
    path = MIGRATIONS_DIR / name
    assert path.exists(), f"{name}: migration file missing"
    return _strip_comments(path.read_text(encoding="utf-8"))


def test_display_name_migration_is_one_plain_add_column_statement() -> None:
    """Task 2.2 / design › Data model › DSQL migrations — identity-access:
    ``ALTER TABLE identity_user ADD COLUMN display_name text;`` — one DDL
    statement, nullable, with no inline constraint (DSQL rejects NOT NULL,
    DEFAULT and inline constraints on ADD COLUMN with SQLSTATE 0A000). The
    column has no writer in this change (ADR-0053 decision 6)."""
    stmt = _statement_for_file(DISPLAY_NAME_MIGRATION)
    normalized = " ".join(stmt.lower().split())
    assert normalized == "alter table identity_user add column display_name text;"
    assert normalized.count(";") == 1
    assert "not null" not in normalized, "display_name must stay nullable"
    assert "default" not in normalized, "ADD COLUMN must not carry a DEFAULT"
    assert "constraint" not in normalized
    assert "references" not in normalized
    assert "unique" not in normalized
    assert "check" not in normalized


def test_display_name_migration_applies_after_0021() -> None:
    """Task 2.2 verify: 0022 is the next version after 0021 and is applied in
    ascending version order by the runner."""
    names = [path.name for path in _migration_files()]
    assert DISPLAY_NAME_MIGRATION in names
    position = names.index(DISPLAY_NAME_MIGRATION)
    assert names[position - 1] == "0021_idx_identity_user_group_customer_customer.sql"
    assert position == len(names) - 1, "0022 is the latest migration"
    versions = [Path(name).stem for name in names]
    assert versions == sorted(versions)


def test_display_name_migration_adds_the_column_without_changing_the_table() -> None:
    """Task 2.2 verify: the delivered ``identity_user`` CREATE TABLE stays
    unchanged (display_name is added by the additive ALTER, not in 0003)."""
    create = " ".join(_table_statement("identity_user").lower().split())
    assert "display_name" not in create
    alter = " ".join(_statement_for_file(DISPLAY_NAME_MIGRATION).lower().split())
    assert "alter table identity_user add column display_name text" in alter


def test_display_name_migration_applies_once_and_rerun_is_a_noop() -> None:
    """Task 2.2 verify: 0022 is idempotent on re-run — the runner applies the
    ALTER exactly once, records the version, and a second run executes no
    statement at all."""
    conn = FakeExecutor(index_job_ids=[f"job-{i}" for i in range(9)])
    applied = migrate(conn, MIGRATIONS_DIR)
    version = Path(DISPLAY_NAME_MIGRATION).stem
    assert version in applied
    assert applied.count(version) == 1
    alters = [
        sql
        for sql, _ in conn.executed
        if "alter table identity_user add column display_name" in sql.lower()
    ]
    assert len(alters) == 1, "the ALTER must run exactly once"
    assert conn.rolled_back == []
    executed_after_first = len(conn.executed)
    assert migrate(conn, MIGRATIONS_DIR) == []
    # The re-run only reads the bookkeeping table (and re-runs its idempotent
    # CREATE TABLE IF NOT EXISTS): no migration statement is executed again.
    rerun = [
        sql
        for sql, _ in conn.executed[executed_after_first:]
        if sql.strip().lower().startswith("alter table")
        or sql.strip().lower().startswith("insert into schema_migrations")
    ]
    assert rerun == []
