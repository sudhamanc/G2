"""Migration tests (tasks 2.1, 2.2): DSQL-conformant static DDL, applied
idempotently through ``galaxy_common.db.migrate``, outbox parity with py-common."""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "migrations"
OUTBOX_DIR = ROOT / "outbox"
SRC_DIR = ROOT / "src" / "service_catalog"

EXPECTED_TABLES = {
    "service_catalog_spec",
    "service_catalog_characteristic",
    "service_catalog_pattern",
    "service_catalog_dry_run",
    "service_catalog_rule",
    "service_catalog_rule_target",
    "service_catalog_rule_head",
    "service_catalog_reference_data",
}
#: The 16 async indexes of the design (14 here + 2 reference-data + the
#: outbox index in outbox/).
EXPECTED_INDEXES = {
    "idx_sc_spec_lifecycle",
    "idx_sc_spec_role",
    "idx_sc_spec_created",
    "idx_sc_spec_pattern",
    "idx_sc_char_spec",
    "idx_sc_pattern_spec",
    "idx_sc_pattern_lifecycle",
    "idx_sc_pattern_created",
    "idx_sc_dry_run_pattern",
    "idx_sc_rule_psv",
    "idx_sc_rule_lifecycle",
    "idx_sc_rule_created",
    "idx_sc_target_rule",
    "idx_sc_target_spec",
    "idx_sc_reference_data_type",
    "idx_sc_reference_data_status",
}


def _strip(sql: str) -> str:
    return "\n".join(
        line for line in sql.splitlines() if not line.strip().startswith("--")
    ).strip()


def _files(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    return sorted(directory.glob("*.sql"))


def _statements() -> list[str]:
    return [_strip(p.read_text(encoding="utf-8")) for p in _files()]


def test_files_match_runner_pattern_and_are_contiguous() -> None:
    names = [p.name for p in _files()]
    assert all(re.match(r"^\d{4}_.+\.sql$", n) for n in names)
    assert [int(n[:4]) for n in names] == list(range(1, len(names) + 1))
    assert len(names) == 8 + len(EXPECTED_INDEXES)


def test_each_file_is_exactly_one_static_statement() -> None:
    for path in _files() + _files(OUTBOX_DIR):
        body = _strip(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1 and body.endswith(";"), path.name
        assert not re.search(r"\{[A-Za-z_]", body), path.name
        assert "%" not in body, path.name


def test_all_design_tables_created() -> None:
    created = {
        s.split("(", 1)[0].split()[2]
        for s in _statements()
        if s.lower().startswith("create table ")
    }
    assert created == EXPECTED_TABLES


def test_no_dsql_unsupported_syntax() -> None:
    sql = " ".join(
        _statements() + [_strip(p.read_text()) for p in _files(OUTBOX_DIR)]
    ).lower()
    for banned in (
        "create type",
        "truncate",
        "temporary",
        "create extension",
        "references",
        "on delete",
        "foreign key",
    ):
        assert banned not in sql, banned


def test_uuid_primary_keys_and_text_check_enums() -> None:
    for s in _statements():
        if s.lower().startswith("create table service_catalog_rule_head"):
            assert "product_spec_id text primary key" in s.lower()
        elif s.lower().startswith("create table "):
            assert "id uuid primary key default gen_random_uuid()" in re.sub(
                r"\s+", " ", s.lower()
            )
    all_sql = re.sub(r"\s+", " ", " ".join(_statements()))
    assert "lifecycle_status IN ('draft','test','active','retired')" in all_sql
    assert "lifecycle_status IN ('draft','test','published','retired')" in all_sql
    assert "lifecycle_status IN ('draft','active','retired')" in all_sql
    assert "service_role IN ('CFS','RFS')" in all_sql


def test_key_constraints_and_guard_row() -> None:
    sql = re.sub(r"\s+", " ", " ".join(_statements()))
    for c in (
        "UNIQUE (family_key, version_number)",
        "UNIQUE (spec_id, version_number)",
        "UNIQUE (pattern_id, content_sha256)",
        "UNIQUE (product_spec_id, version_number)",
        "UNIQUE (rule_id, spec_id)",
        "UNIQUE (rule_id, position)",
        "char_length(content_sha256) = 64",
    ):
        assert c in sql, c
    head = re.sub(
        r"\s+",
        " ",
        next(
            s for s in _statements() if "service_catalog_rule_head" in s.split("(")[0]
        ),
    )
    assert (
        "active_rule_id uuid" in head
        and "row_version integer NOT NULL DEFAULT 0" in head
    )
    assert "fulfillment_pattern_id uuid" in sql  # the single `fulfillable` source


def test_reference_data_table_constraints() -> None:
    """add-reference-data-management task 3.1: the identical shape to
    product-catalog's 0008 with the service-catalog type set and the delivered
    sc_ constraint naming; the F-2 description bound is a nullable CHECK."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table service_catalog_reference_data ")
    )
    lowered = re.sub(r"\s+", " ", stmt.lower())
    assert "unique (type, code)" in lowered
    assert "constraint uq_sc_reference_data_type_code" in lowered
    assert "type in ('milestonecode', 'jeopardycode')" in lowered
    assert "constraint ck_sc_reference_data_type" in lowered
    assert "status in ('active', 'retired')" in lowered
    assert "constraint ck_sc_reference_data_status" in lowered
    # F-2: the nullable description bound (char_length CHECK).
    assert "check (char_length(description) <= 2000)" in lowered
    # The code/name length bounds (contract mirror).
    assert "check (char_length(code) between 1 and 128)" in lowered
    assert "check (char_length(name) between 1 and 256)" in lowered
    # attributes is jsonb with a static default — never indexed (see the
    # index test); created_by is the audit column (caller sub).
    assert "attributes jsonb not null default '{}'::jsonb" in lowered
    assert "created_by text not null" in lowered


def test_reference_data_indexes_are_async_on_type_and_status() -> None:
    """The two collection filters (type, status) each get one ASYNC index;
    nothing indexes the jsonb ``attributes`` column."""
    index_statements = [
        s
        for s in _statements()
        if s.lower().startswith("create index")
        and "service_catalog_reference_data" in s.lower()
    ]
    assert len(index_statements) == 2
    targets = {re.sub(r"\s+", " ", s.lower()) for s in index_statements}
    assert (
        "create index async idx_sc_reference_data_type on "
        "service_catalog_reference_data (type);" in targets
    )
    assert (
        "create index async idx_sc_reference_data_status on "
        "service_catalog_reference_data (status);" in targets
    )
    for stmt in index_statements:
        assert "attributes" not in stmt.lower()


def test_indexes_are_async_one_each_and_never_on_jsonb() -> None:
    idx = [
        s
        for s in _statements()
        if s.lower().startswith("create ") and "index" in s.lower().split("(")[0]
    ]
    assert len(idx) == len(EXPECTED_INDEXES)
    names = set()
    for s in idx:
        assert s.startswith("CREATE INDEX ASYNC "), s
        names.add(s.split()[3])
        for jsonb_col in (
            "content ",
            "condition",
            "allowed_values",
            "mappings",
            "payload",
        ):
            assert f"({jsonb_col}" not in s
    assert names == EXPECTED_INDEXES


def test_every_filtered_or_sorted_column_has_an_index_file() -> None:
    """Columns the repository filters/sorts on (name is a documented exception)."""
    repo = (SRC_DIR / "repository.py").read_text()
    indexed = " ".join(
        s.split("ON ", 1)[1] for s in _statements() if s.startswith("CREATE INDEX")
    )
    for table, col in [
        ("service_catalog_spec", "lifecycle_status"),
        ("service_catalog_spec", "service_role"),
        ("service_catalog_spec", "created_at, id"),
        ("service_catalog_pattern", "spec_id"),
        ("service_catalog_pattern", "lifecycle_status"),
        ("service_catalog_pattern", "created_at, id"),
        ("service_catalog_rule", "product_spec_id"),
        ("service_catalog_rule", "lifecycle_status"),
        ("service_catalog_rule", "created_at, id"),
        ("service_catalog_rule_target", "spec_id"),
        ("service_catalog_rule_target", "rule_id"),
        ("service_catalog_dry_run", "pattern_id"),
        ("service_catalog_characteristic", "spec_id"),
        ("service_catalog_spec", "fulfillment_pattern_id"),
        ("service_catalog_reference_data", "type"),
        ("service_catalog_reference_data", "status"),
    ]:
        assert f"{table} ({col})" in indexed, (table, col)
    assert "ORDER BY created_at, id" in repo  # collection order (rc-7)


def test_migrate_applies_everything_once_and_rerun_is_noop() -> None:
    conn = FakeExecutor(
        index_job_ids=[f"job-{i}" for i in range(len(EXPECTED_INDEXES))]
    )
    applied = migrate(conn, MIGRATIONS_DIR)
    assert len(applied) == len(_files()) and applied == sorted(applied)
    assert len(conn.waited_jobs) == len(EXPECTED_INDEXES)
    assert conn.rolled_back == []
    before = len(conn.executed)
    assert migrate(conn, MIGRATIONS_DIR) == []
    assert not [
        s
        for s, _ in conn.executed[before:]
        if s.strip().lower().startswith("create ") and "schema_migrations" not in s
    ]


def test_outbox_files_derived_from_outbox_ddl() -> None:
    files = _files(OUTBOX_DIR)
    assert len(files) == len(OUTBOX_DDL) == 2
    for path, ddl in zip(files, OUTBOX_DDL, strict=True):
        assert _strip(path.read_text()) == ddl.replace(
            "outbox", "service_catalog_outbox"
        )


def test_outbox_migrates_idempotently() -> None:
    conn = FakeExecutor(index_job_ids=["j1"])
    assert len(migrate(conn, OUTBOX_DIR)) == 2
    assert migrate(conn, OUTBOX_DIR) == []
