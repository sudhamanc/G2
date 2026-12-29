"""Migration tests for the product-catalog tables (tasks 2.1, 3.1).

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

And the add-archetype-registry task 3.1 checks: migrations 0030–0033
(nullable declaration columns, idempotent seed-row backfill, async index) and
the parity of the 0032 literals with ``product_catalog.seed.seed_ids()`` and
the ``product_catalog.seed_declarations`` constants (design › Data model ›
product-catalog migrations; › Seed catalogue; threat-model V-4/R-3).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

from product_catalog import seed

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"

#: The ``product_``-prefixed tables the design's data model defines (design §2
#: + add-reference-data-management + add-catalog-effective-dates-and-promotion
#: › Data model); the ninth (``product_catalog_outbox``) lives in ``outbox/``.
EXPECTED_TABLES = {
    "product_specification",
    "product_characteristic",
    "product_service_link",
    "product_spec_usage",
    "product_catalog_reference_data",
    # add-catalog-effective-dates-and-promotion (tasks 2.2 / 3.3 mirror):
    "product_promotion_request",
    "product_promotion_family_guard",
    "product_catalog_audit_record",
}

#: The async index statements in ``migrations/`` (design §2 + the reference-data
#: ``type``/``status`` indexes + the effective-dates/promotion/audit indexes of
#: add-catalog-effective-dates-and-promotion + the add-archetype-registry
#: ``idx_product_spec_archetype`` on ``archetype_code``).
EXPECTED_ASYNC_INDEXES = 13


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
        assert lowered.startswith(
            ("create index async", "create unique index async")
        ), stmt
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
            # The family-guard row is keyed by family_key (text) — the delivered
            # guard-row technique (rule_head), not a uuid id (design › Data model).
            if "product_promotion_family_guard" in stmt.lower().split("(")[0]:
                assert "family_key text primary key" in stmt.lower()
                continue
            assert "uuid primary key default gen_random_uuid()" in stmt.lower(), stmt


# --------------------------------------------------------------------------
# add-catalog-effective-dates-and-promotion — tasks 2.1 / 2.2
# --------------------------------------------------------------------------


def _norm(stmt: str) -> str:
    return re.sub(r"\s+", " ", stmt.lower())


def test_environment_column_backfill_and_check() -> None:
    """Task 2.1: the environment column is added nullable (DSQL does not support
    DEFAULT on ADD COLUMN), backfilled by an idempotent UPDATE, then pinned by a
    NOT VALID CHECK + an async VALIDATE job (DSQL cannot SET NOT NULL)."""
    sql = [_norm(s) for s in _statements()]
    assert any(
        s.startswith("alter table product_specification add column environment text;")
        and "default" not in s
        for s in sql
    )
    assert any(
        s
        == "update product_specification set environment = 'dev' where environment is null;"
        for s in sql
    )
    assert any(
        "add constraint ck_product_spec_environment check (environment is not null "
        "and environment in ('dev', 'test', 'prod')) not valid;" in s
        for s in sql
    )
    assert any(
        s
        == "alter table async product_specification validate constraint ck_product_spec_environment;"
        for s in sql
    )


def test_effective_date_columns_and_window_check() -> None:
    """Task 2.1: valid_from/valid_to are typed timestamptz; the window CHECK
    (valid_to > valid_from when both set) is NOT VALID + VALIDATE."""
    sql = [_norm(s) for s in _statements()]
    assert any(
        s == "alter table product_specification add column valid_from timestamptz;"
        for s in sql
    )
    assert any(
        s == "alter table product_specification add column valid_to timestamptz;"
        for s in sql
    )
    assert any(
        "add constraint ck_product_spec_valid_window check (valid_from is null or "
        "valid_to is null or valid_to > valid_from) not valid;" in s
        for s in sql
    )
    assert any(
        s
        == "alter table async product_specification validate constraint ck_product_spec_valid_window;"
        for s in sql
    )


def test_unique_rekey_creates_before_dropping() -> None:
    """Task 2.1 (D2): the widened (family_key, environment, version_number)
    unique index is created BEFORE the delivered UNIQUE(family_key,
    version_number) constraint is dropped — uniqueness is never unguarded."""
    stmts = _statements()
    create_idx = next(
        i
        for i, s in enumerate(stmts)
        if "create unique index async uq_product_spec_family_env_version" in _norm(s)
    )
    drop_cons = next(
        i
        for i, s in enumerate(stmts)
        if "drop constraint uq_product_spec_family_version" in _norm(s)
    )
    assert create_idx < drop_cons, (
        "the new unique index must land before the old constraint drops"
    )
    assert (
        _norm(stmts[create_idx])
        == "create unique index async uq_product_spec_family_env_version "
        "on product_specification (family_key, environment, version_number);"
    )


def test_environment_and_expiry_indexes() -> None:
    """Task 2.1: the environment filter index and the expiry-sweep composite
    index (lifecycle_status, valid_to) exist as ASYNC indexes."""
    targets = {_norm(s) for s in _statements() if s.lower().startswith("create index")}
    assert (
        "create index async idx_product_spec_environment on product_specification (environment);"
        in targets
    )
    assert (
        "create index async idx_product_spec_expiry on product_specification "
        "(lifecycle_status, valid_to);" in targets
    )


def test_promotion_request_table_constraints() -> None:
    """Task 2.2: the promotion-request table carries typed columns for every
    filtered field and the state / target_environment CHECK enums."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table product_promotion_request ")
    )
    lowered = _norm(stmt)
    assert "family_key text not null" in lowered
    assert "source_version_id uuid not null" in lowered
    assert (
        "target_environment text not null check (target_environment in ('test', 'prod'))"
        in lowered
    )
    assert (
        "state text not null default 'pendingapproval' check (state in ('pendingapproval', "
        "'promoted', 'rejected', 'cancelled', 'rolledback'))" in lowered
    )
    assert "requester_id text not null" in lowered
    assert "approver_id text" in lowered
    assert "rollback_point_version_id uuid" in lowered
    assert "applied_version_id uuid" in lowered
    assert "row_version integer not null default 0" in lowered
    assert "decided_at timestamptz" in lowered
    assert "rolled_back_at timestamptz" in lowered


def test_family_guard_table() -> None:
    """Task 2.2: the write-skew serializer is one row per family (PK family_key)."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table product_promotion_family_guard ")
    )
    lowered = _norm(stmt)
    assert "family_key text primary key" in lowered
    assert "row_version integer not null default 0" in lowered
    assert "updated_at timestamptz not null default now()" in lowered


def test_audit_record_table_constraints() -> None:
    """Task 2.2: the audit table follows the ADR-0021 shape + environment and
    carries NO order_id (catalogs have no orders); the jsonb value maps are
    never indexed."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table product_catalog_audit_record ")
    )
    lowered = _norm(stmt)
    assert "order_id" not in lowered, "catalog audit records carry no order_id"
    assert (
        "entity_type text not null check (entity_type in ('productspecification', "
        "'promotionrequest'))" in lowered
    )
    assert (
        "action text not null check (action in ('created', 'updated', 'lifecycletransition', "
        "'deleted', 'expiryretired', 'promotioncreated', 'promotionapproved', "
        "'promotionrejected', 'promotioncancelled', 'promotionapplied', 'promotionrolledback'))"
        in lowered
    )
    assert (
        "actor_type text not null check (actor_type in ('human', 'system', 'agent'))"
        in lowered
    )
    assert (
        "environment text not null check (environment in ('dev', 'test', 'prod'))"
        in lowered
    )
    assert "correlation_id text not null" in lowered
    assert "old_values jsonb not null default '{}'::jsonb" in lowered
    assert "new_values jsonb not null default '{}'::jsonb" in lowered
    assert "context jsonb not null default '{}'::jsonb" in lowered
    assert "recorded_at timestamptz not null default now()" in lowered


def test_promotion_and_audit_indexes_are_async() -> None:
    """Task 2.2: the four promotion/audit async indexes exist and never touch a
    jsonb column."""
    index_statements = [
        s
        for s in _statements()
        if s.lower().startswith("create index")
        and (
            "product_promotion_request" in s.lower()
            or "product_catalog_audit_record" in s.lower()
        )
    ]
    assert len(index_statements) == 4
    targets = {_norm(s) for s in index_statements}
    assert (
        "create index async idx_product_promotion_family_state on product_promotion_request "
        "(family_key, state);" in targets
    )
    assert (
        "create index async idx_product_promotion_recency on product_promotion_request "
        "(family_key, target_environment, state, decided_at);" in targets
    )
    assert (
        "create index async idx_product_audit_entity on product_catalog_audit_record "
        "(entity_type, entity_id, recorded_at);" in targets
    )
    assert (
        "create index async idx_product_audit_actor on product_catalog_audit_record "
        "(actor_id, recorded_at);" in targets
    )
    for stmt in index_statements:
        assert "old_values" not in stmt.lower()
        assert "new_values" not in stmt.lower()
        assert "context" not in stmt.lower()


# --------------------------------------------------------------------------
# add-archetype-registry — task 3.1: product_specification declaration
# --------------------------------------------------------------------------

_DECLARATION_MIGRATIONS = [
    "0030_product_spec_archetype_column.sql",
    "0031_product_spec_modifiers_column.sql",
    "0032_product_spec_declaration_backfill.sql",
    "0033_idx_product_spec_archetype.sql",
]


def _backfill_sql() -> str:
    return _strip_comments(
        (MIGRATIONS_DIR / "0032_product_spec_declaration_backfill.sql").read_text(
            encoding="utf-8"
        )
    )


def _backfill_parts() -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Extract the two CASE maps and the WHERE id list from migration 0032."""
    sql = _backfill_sql()
    archetype_case = re.search(
        r"archetype_code\s*=\s*CASE\s+id\s+(?P<body>.*?)\s+END\s*,",
        sql,
        re.IGNORECASE | re.DOTALL,
    )
    modifiers_case = re.search(
        r"modifiers\s*=\s*CASE\s+id\s+(?P<body>.*?)\s+END\s+WHERE",
        sql,
        re.IGNORECASE | re.DOTALL,
    )
    where_clause = re.search(
        r"WHERE\s+id\s+IN\s*\((?P<ids>[^)]*)\)\s+AND\s+archetype_code\s+IS\s+NULL\s*;",
        sql,
        re.IGNORECASE | re.DOTALL,
    )
    assert archetype_case is not None, "0032: archetype_code CASE not found"
    assert modifiers_case is not None, "0032: modifiers CASE not found"
    assert where_clause is not None, "0032: idempotent WHERE clause not found"

    def _when_map(block: str, suffix: str = "") -> dict[str, str]:
        pattern = r"WHEN\s+'([^']+)'\s+THEN\s+'([^']+)'" + (
            re.escape(suffix) if suffix else ""
        )
        pairs = re.findall(pattern, block, re.IGNORECASE)
        ids = [pair[0] for pair in pairs]
        assert len(ids) == len(set(ids)), "0032: duplicate WHEN id in CASE"
        return dict(pairs)

    archetype_map = _when_map(archetype_case.group("body"))
    modifiers_map = _when_map(modifiers_case.group("body"), suffix="::jsonb")
    where_ids = re.findall(r"'([^']+)'", where_clause.group("ids"))
    return archetype_map, modifiers_map, where_ids


def test_declaration_migrations_land_after_0029_in_order() -> None:
    """0030–0033 are contiguous after the delivered 0029, in the fixed order
    of design › Data model › product-catalog migrations."""
    names = [path.name for path in _migration_files()]
    assert names[29:] == _DECLARATION_MIGRATIONS
    assert [int(name[:4]) for name in names] == list(range(1, len(names) + 1))


def test_archetype_and_modifiers_columns_are_added_nullable_without_default() -> None:
    """0030/0031: DSQL does not support DEFAULT on ADD COLUMN and the columns
    stay nullable — no NOT NULL / VALIDATE (VS-ADV-1 residual, task 3.1)."""
    sql = [_norm(stmt) for stmt in _statements()]
    assert "alter table product_specification add column archetype_code text;" in sql
    assert "alter table product_specification add column modifiers jsonb;" in sql
    for stmt in sql:
        if "archetype_code" in stmt or "modifiers" in stmt:
            assert "default" not in stmt, "DSQL: no DEFAULT on ADD COLUMN"
            assert "not null" not in stmt, "columns stay nullable (VS-ADV-1)"
            assert "validate constraint" not in stmt, "no VALIDATE (VS-ADV-1)"


def test_declaration_backfill_is_idempotent_dml_for_exactly_the_seed_rows() -> None:
    """0032: DML-only UPDATE guarded by ``archetype_code IS NULL``; only the
    five deterministic seed rows are listed in the CASE maps and the WHERE, so
    a row outside the seed set is untouched and a re-run changes nothing."""
    sql = _backfill_sql()
    assert _norm(sql).startswith("update product_specification set ")
    assert "insert" not in sql.lower()
    assert sql.endswith(";")
    archetype_map, modifiers_map, where_ids = _backfill_parts()

    seed_ids = {
        seed.seed_ids()[key]
        for key in ("spec", "lifecycle_spec", "edev_v1", "edev_v2", "etest_v1")
    }
    assert len(where_ids) == 5
    assert set(where_ids) == seed_ids
    assert set(archetype_map) == seed_ids
    assert set(modifiers_map) == seed_ids
    assert not (set(archetype_map) - set(where_ids)), "every CASE row is in the WHERE"

    # Each jsonb literal is a normalised declaration array (sorted by code).
    for raw in modifiers_map.values():
        declarations = json.loads(raw)
        codes = [item["modifier"] for item in declarations]
        assert codes == sorted(codes), "declarations must be sorted by modifier code"
        assert len(codes) == len(set(codes))

    # Emulate the idempotent statement: only rows whose archetype_code is NULL
    # and whose id is in the list are updated; a second run selects nothing.
    rows: dict[str, dict[str, Any]] = {
        row_id: {"archetype_code": None, "modifiers": None} for row_id in where_ids
    }
    non_seed = "00000000-0000-4000-8000-000000000000"
    rows[non_seed] = {"archetype_code": None, "modifiers": None}
    where_set = set(where_ids)

    def _apply(table: dict[str, dict[str, Any]]) -> int:
        changed = 0
        for row_id, row in table.items():
            if row_id in where_set and row["archetype_code"] is None:
                row["archetype_code"] = archetype_map[row_id]
                row["modifiers"] = json.loads(modifiers_map[row_id])
                changed += 1
        return changed

    assert _apply(rows) == 5
    assert rows[non_seed] == {"archetype_code": None, "modifiers": None}
    after_first = {row_id: dict(row) for row_id, row in rows.items()}
    assert _apply(rows) == 0
    assert rows == after_first


def test_declaration_backfill_parity_with_seed_ids_and_seed_declarations() -> None:
    """0032 literals equal ``product_catalog.seed.seed_ids()`` and the
    declarations equal the ``product_catalog.seed_declarations`` constants."""
    from product_catalog import seed_declarations

    archetype_map, modifiers_map, where_ids = _backfill_parts()
    ids = seed.seed_ids()
    expected: dict[str, dict[str, Any]] = {
        ids["spec"]: seed_declarations.AGREEMENT_DEMO_DECLARATION,
        ids["lifecycle_spec"]: seed_declarations.LIFECYCLE_DEMO_DECLARATION,
        ids["edev_v1"]: seed_declarations.EFFECTIVE_DATES_DEMO_DECLARATION,
        ids["edev_v2"]: seed_declarations.EFFECTIVE_DATES_DEMO_DECLARATION,
        ids["etest_v1"]: seed_declarations.EFFECTIVE_DATES_DEMO_DECLARATION,
    }
    assert set(where_ids) == set(expected)
    assert set(archetype_map) == set(expected)
    assert set(modifiers_map) == set(expected)
    for seed_id, declaration in expected.items():
        assert archetype_map[seed_id] == declaration["archetype"]
        assert json.loads(modifiers_map[seed_id]) == declaration["modifiers"]


def test_seed_declaration_constants_are_normalised_and_match_the_seed_catalogue() -> (
    None
):
    """The three constants carry the design › Seed catalogue declarations,
    normalised (sorted by modifier code)."""
    from product_catalog import seed_declarations

    assert seed_declarations.AGREEMENT_DEMO_DECLARATION == {
        "archetype": "managed-hardware-service",
        "modifiers": [
            {"modifier": "billingModel", "value": "flatRecurring"},
            {"modifier": "buildRequired", "value": "no"},
            {"modifier": "delivery", "value": "onNet"},
            {"modifier": "equipmentOwnership", "value": "rental"},
            {"modifier": "highAvailability", "value": "no"},
            {"modifier": "install", "value": "self"},
            {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
            {"modifier": "siteBound", "value": "yes"},
        ],
    }
    assert seed_declarations.LIFECYCLE_DEMO_DECLARATION == {
        "archetype": "dedicated-connectivity",
        "modifiers": [
            {"modifier": "billingModel", "value": "flatRecurring"},
            {"modifier": "buildRequired", "value": "no"},
            {"modifier": "delivery", "value": "onNet"},
            {"modifier": "highAvailability", "value": "no"},
            {"modifier": "install", "value": "pro"},
            {"modifier": "siteBound", "value": "yes"},
        ],
    }
    assert seed_declarations.EFFECTIVE_DATES_DEMO_DECLARATION == {
        "archetype": "pure-service",
        "modifiers": [
            {"modifier": "billingModel", "value": "usage"},
            {"modifier": "highAvailability", "value": "no"},
            {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
        ],
    }


def test_async_index_on_archetype_code_and_never_on_modifiers() -> None:
    """0033: one ASYNC index on ``archetype_code``; the jsonb ``modifiers``
    column is never indexed (DSQL rule 5)."""
    sql = [_norm(stmt) for stmt in _statements()]
    assert (
        "create index async idx_product_spec_archetype on "
        "product_specification (archetype_code);" in sql
    )
    for stmt in sql:
        if stmt.startswith(("create index", "create unique index")):
            assert "modifiers" not in stmt, "jsonb modifiers must never be indexed"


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
