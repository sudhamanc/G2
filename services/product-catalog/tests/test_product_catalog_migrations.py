"""Migration tests for the product-catalog tables (task 2.1).

Two layers, per the task's verify criterion:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (uuid PKs via ``gen_random_uuid()``, ``text``+``CHECK`` enums,
   ``CREATE INDEX ASYNC``, jsonb never indexed, no f-string interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing.

Plus the ``product_catalog_outbox`` parity: the ``outbox/`` files are derived
from py-common's ``OUTBOX_DDL`` (table renamed per the m-0027/D9 resolution),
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

#: The five ``product_``-prefixed tables the design's data model defines
#: (design §2 + add-reference-data-management › Data model); the sixth
#: (``product_catalog_outbox``) lives in ``outbox/``.
EXPECTED_TABLES = {
    "product_specification",
    "product_characteristic",
    "product_service_link",
    "product_spec_usage",
    "product_catalog_reference_data",
}

#: The five async index statements in ``migrations/`` (design §2 + the
#: reference-data ``type``/``status`` indexes, add-reference-data-management).
EXPECTED_ASYNC_INDEXES = 5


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
    """No f-string/format markers: migrations are static DDL (the task's
    verify criterion). ``'{}'::jsonb`` is a static literal (no identifier
    inside the braces), so the check targets ``{identifier`` shapes only."""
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


def test_specification_has_unique_family_version_and_lifecycle_check() -> None:
    spec = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_specification ")
    )
    lowered = spec.lower()
    assert "unique (family_key, version_number)" in lowered
    assert (
        "check (lifecycle_status in ('draft', 'test', 'active', 'retired'))"
        in (lowered.replace("\n", " ").replace("  ", " "))
        or "lifecycle_status in ('draft', 'test', 'active', 'retired')" in lowered
    )


def test_characteristic_value_constraints_is_jsonb_and_value_type_checked() -> None:
    char = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_characteristic ")
    )
    lowered = char.lower()
    assert "value_constraints jsonb" in lowered
    assert "value_type in ('string', 'integer', 'decimal', 'boolean')" in lowered


def test_service_link_role_and_reference_checks() -> None:
    link = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_service_link ")
    )
    lowered = link.lower()
    assert "role in ('cfs', 'rfs')" in lowered
    assert "service_specification_id is not null" in lowered
    assert "service_specification_href is not null" in lowered


def test_foreign_keys_are_plain_references_without_cascade() -> None:
    """design §2: plain ``REFERENCES`` without ``ON DELETE CASCADE`` — the
    delete path removes child rows explicitly."""
    all_sql = " ".join(_statements()).lower()
    assert "references product_specification(id)" in all_sql
    assert "on delete cascade" not in all_sql


def test_every_index_is_async_and_never_touches_jsonb() -> None:
    index_statements = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(("create index", "create unique index"))
    ]
    assert len(index_statements) == EXPECTED_ASYNC_INDEXES
    for stmt in index_statements:
        lowered = stmt.lower()
        assert lowered.startswith(("create index async",)), stmt
        assert "value_constraints" not in lowered, "jsonb must never be indexed"


def test_reference_data_table_constraints() -> None:
    """add-reference-data-management task 2.1: the registry table carries the
    ``(type, code)`` uniqueness guard, the text+CHECK enums and the F-2
    description bound; ``attributes`` is jsonb (never indexed)."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table product_catalog_reference_data ")
    )
    lowered = re.sub(r"\s+", " ", stmt.lower())
    assert "unique (type, code)" in lowered
    assert "constraint uq_product_reference_data_type_code" in lowered
    assert "type in ('vendor', 'accessprovider', 'reasoncode')" in lowered
    assert "constraint ck_product_reference_data_type" in lowered
    assert "status in ('active', 'retired')" in lowered
    assert "constraint ck_product_reference_data_status" in lowered
    # F-2: the nullable description bound (char_length CHECK).
    assert "check (char_length(description) <= 2000)" in lowered
    # The code/name length bounds (contract mirror).
    assert "check (char_length(code) between 1 and 128)" in lowered
    assert "check (char_length(name) between 1 and 256)" in lowered
    # attributes is jsonb with a static default — never indexed (see the
    # index test below); created_by is the audit column (caller sub).
    assert "attributes jsonb not null default '{}'::jsonb" in lowered
    assert "created_by text not null" in lowered


def test_reference_data_indexes_are_async_on_type_and_status() -> None:
    """The two collection filters (type, status) each get one ASYNC index;
    nothing indexes the jsonb ``attributes`` column."""
    index_statements = [
        s
        for s in _statements()
        if s.lower().startswith("create index")
        and "product_catalog_reference_data" in s.lower()
    ]
    assert len(index_statements) == 2
    targets = {re.sub(r"\s+", " ", s.lower()) for s in index_statements}
    assert (
        "create index async idx_product_reference_data_type on "
        "product_catalog_reference_data (type);" in targets
    )
    assert (
        "create index async idx_product_reference_data_status on "
        "product_catalog_reference_data (status);" in targets
    )
    for stmt in index_statements:
        assert "attributes" not in stmt.lower()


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
# 2. Idempotent application through galaxy_common.db.migrate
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
        if sql.strip().lower().startswith(("create ", "insert into product"))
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
# 3. product_catalog_outbox parity with py-common's OUTBOX_DDL (m-0027/D9)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement with
    the table renamed ``outbox`` → ``product_catalog_outbox`` — statement for
    statement, so the custom resource's bundled copy stays faithful to
    py-common's contract."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "product_catalog_outbox")
        assert body == expected, f"{path.name} drifted from OUTBOX_DDL"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"
        assert body.endswith(";")
