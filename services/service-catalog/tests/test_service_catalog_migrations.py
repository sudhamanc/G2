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
    # add-catalog-effective-dates-and-promotion (tasks 3.2 / 3.3):
    "service_catalog_promotion_request",
    "service_catalog_promotion_family_guard",
    "service_catalog_audit_record",
    # add-archetype-registry (task 2.1):
    "service_catalog_archetype",
    "service_catalog_archetype_variant",
    "service_catalog_modifier",
    "service_catalog_registry_guard",
}
#: The async index names of the design (16 delivered + 2 reference-data + the
#: effective-dates/promotion/audit indexes of add-catalog-effective-dates-and-
#: promotion + the five registry indexes of add-archetype-registry; the outbox
#: index lives in outbox/).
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
    # add-catalog-effective-dates-and-promotion:
    "uq_sc_spec_family_env_version",
    "idx_sc_spec_environment",
    "idx_sc_spec_expiry",
    "uq_sc_rule_psv_env_version",
    "idx_sc_rule_environment",
    "idx_sc_promotion_family_state",
    "idx_sc_promotion_recency",
    "idx_sc_audit_entity",
    "idx_sc_audit_actor",
    # add-archetype-registry (task 2.1):
    "idx_sc_archetype_status",
    "idx_sc_archetype_pattern",
    "idx_sc_variant_archetype",
    "idx_sc_variant_pattern",
    "idx_sc_modifier_status",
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
    # 66 migration files: 24 delivered + 30 from add-catalog-effective-dates-
    # and-promotion (tasks 3.1 columns/re-key, 3.2 rule-head copy-swap, 3.3 new
    # tables + indexes) + 12 from add-archetype-registry (task 2.1, 0055–0066).
    assert len(names) == 66


def test_each_file_is_exactly_one_static_statement() -> None:
    for path in _files() + _files(OUTBOX_DIR):
        body = _strip(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1 and body.endswith(";"), path.name
        assert not re.search(r"\{[A-Za-z_]", body), path.name
        assert "%" not in body, path.name


def test_all_design_tables_created() -> None:
    # Net final table set: process statements in order — CREATE TABLE adds,
    # DROP TABLE removes, ALTER TABLE … RENAME TO swaps (the rule-head copy-swap
    # creates _v2, drops the old table and renames _v2 back to the delivered
    # name, so the final set carries ``service_catalog_rule_head`` and not
    # ``_v2``).
    created: set[str] = set()
    for s in _statements():
        low = s.lower()
        if low.startswith("create table "):
            created.add(s.split("(", 1)[0].split()[2])
        elif low.startswith("drop table "):
            created.discard(s.split()[2].rstrip(";"))
        elif low.startswith("alter table ") and " rename to " in low:
            parts = s.split()
            created.discard(parts[2])
            created.add(parts[parts.index("TO") + 1].rstrip(";"))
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
        head = s.lower().split("(", 1)[0]
        if head.startswith("create table service_catalog_rule_head_v2"):
            # The copy-swap replacement carries the widened composite key.
            assert "primary key (product_spec_id, environment)" in s.lower()
        elif head.startswith("create table service_catalog_rule_head"):
            assert "product_spec_id text primary key" in s.lower()
        elif head.startswith("create table service_catalog_promotion_family_guard"):
            # The guard row is keyed by family_key (text), not a uuid id.
            assert "family_key text primary key" in s.lower()
        elif head.startswith("create table service_catalog_registry_guard"):
            # The shared registry write-skew guard is keyed by guard_key (text).
            assert "guard_key text primary key" in re.sub(r"\s+", " ", s.lower())
        elif head.startswith("create table "):
            assert "id uuid primary key default gen_random_uuid()" in re.sub(
                r"\s+", " ", s.lower()
            )
    all_sql = re.sub(r"\s+", " ", " ".join(_statements()))
    assert "lifecycle_status IN ('draft','test','active','retired')" in all_sql
    assert "lifecycle_status IN ('draft','test','published','retired')" in all_sql
    assert "lifecycle_status IN ('draft','active','retired')" in all_sql
    assert "service_role IN ('CFS','RFS')" in all_sql
    all_sql_norm = re.sub(r"\s+", " ", " ".join(_statements()).lower())
    assert "status in ('active', 'retired')" in all_sql_norm
    assert "value_type in ('enumerated', 'integer')" in all_sql_norm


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
    idx = [s for s in _statements() if re.match(r"CREATE (?:UNIQUE )?INDEX ASYNC ", s)]
    assert len(idx) == len(EXPECTED_INDEXES)
    names = set()
    for s in idx:
        m = re.match(r"CREATE (?:UNIQUE )?INDEX ASYNC (\w+)", s)
        assert m, s
        names.add(m.group(1))
        for jsonb_col in (
            "content ",
            "condition",
            "allowed_values",
            "applicable_modifiers",
            "mappings",
            "payload",
            "old_values",
            "new_values",
            "context",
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


def _norm(stmt: str) -> str:
    return re.sub(r"\s+", " ", stmt.lower())


def test_sc_spec_environment_and_effective_dates() -> None:
    """Task 3.1: service_catalog_spec gains environment (added nullable — DSQL
    does not support DEFAULT on ADD COLUMN — + idempotent backfill + NOT VALID
    CHECK + VALIDATE) and valid_from/valid_to (typed timestamptz + window CHECK
    + VALIDATE)."""
    sql = [_norm(s) for s in _statements()]
    assert any(
        s == "alter table service_catalog_spec add column environment text;"
        for s in sql
    )
    assert any(
        s
        == "update service_catalog_spec set environment = 'dev' where environment is null;"
        for s in sql
    )
    assert any(
        "add constraint ck_sc_spec_environment check (environment is not null and "
        "environment in ('dev', 'test', 'prod')) not valid;" in s
        for s in sql
    )
    assert any(
        s
        == "alter table async service_catalog_spec validate constraint ck_sc_spec_environment;"
        for s in sql
    )
    assert any(
        s == "alter table service_catalog_spec add column valid_from timestamptz;"
        for s in sql
    )
    assert any(
        s == "alter table service_catalog_spec add column valid_to timestamptz;"
        for s in sql
    )
    assert any(
        "add constraint ck_sc_spec_valid_window check (valid_from is null or valid_to "
        "is null or valid_to > valid_from) not valid;" in s
        for s in sql
    )
    assert any(
        s
        == "alter table async service_catalog_spec validate constraint ck_sc_spec_valid_window;"
        for s in sql
    )


def test_sc_spec_unique_rekey_creates_before_dropping() -> None:
    """Task 3.1 (D2): the widened (family_key, environment, version_number)
    unique index is created BEFORE the delivered UNIQUE(family_key,
    version_number) constraint is dropped."""
    stmts = _statements()
    create_idx = next(
        i
        for i, s in enumerate(stmts)
        if "create unique index async uq_sc_spec_family_env_version" in _norm(s)
    )
    drop_cons = next(
        i
        for i, s in enumerate(stmts)
        if "drop constraint uq_sc_spec_family_version" in _norm(s)
    )
    assert create_idx < drop_cons
    assert (
        _norm(stmts[create_idx])
        == "create unique index async uq_sc_spec_family_env_version "
        "on service_catalog_spec (family_key, environment, version_number);"
    )
    targets = {_norm(s) for s in stmts if s.lower().startswith("create index")}
    assert (
        "create index async idx_sc_spec_environment on service_catalog_spec (environment);"
        in targets
    )
    assert (
        "create index async idx_sc_spec_expiry on service_catalog_spec "
        "(lifecycle_status, valid_to);" in targets
    )


def test_sc_rule_environment_and_rekey() -> None:
    """Task 3.1: service_catalog_rule gains environment ONLY (no effective
    dates; added nullable — DSQL does not support DEFAULT on ADD COLUMN — +
    idempotent backfill) + the (product_spec_id, environment, version_number)
    unique re-key."""
    sql = [_norm(s) for s in _statements()]
    assert any(
        s == "alter table service_catalog_rule add column environment text;"
        for s in sql
    )
    assert any(
        s
        == "update service_catalog_rule set environment = 'dev' where environment is null;"
        for s in sql
    )
    assert any(
        "add constraint ck_sc_rule_environment check (environment is not null and "
        "environment in ('dev', 'test', 'prod')) not valid;" in s
        for s in sql
    )
    assert any(
        s
        == "alter table async service_catalog_rule validate constraint ck_sc_rule_environment;"
        for s in sql
    )
    # No effective dates on rules (design › Data model).
    assert not any(
        "add column valid_from" in s and "service_catalog_rule " in s for s in sql
    )
    stmts = _statements()
    create_idx = next(
        i
        for i, s in enumerate(stmts)
        if "create unique index async uq_sc_rule_psv_env_version" in _norm(s)
    )
    drop_cons = next(
        i
        for i, s in enumerate(stmts)
        if "drop constraint uq_sc_rule_psv_version" in _norm(s)
    )
    assert create_idx < drop_cons
    assert (
        _norm(stmts[create_idx])
        == "create unique index async uq_sc_rule_psv_env_version "
        "on service_catalog_rule (product_spec_id, environment, version_number);"
    )
    assert any(
        "create index async idx_sc_rule_environment on service_catalog_rule (environment);"
        == _norm(s)
        for s in stmts
    )


def test_sc_rule_head_copy_swap() -> None:
    """Task 3.2 (D2/ADR-0026 §6): the rule-head re-key is a four-statement
    copy-swap — create _v2 with the widened composite PK, backfill every live
    head row as 'dev' preserving guard state verbatim, drop the old table, and
    rename _v2 to the delivered name."""
    stmts = [_norm(s) for s in _statements()]
    v2 = next(
        s for s in stmts if s.startswith("create table service_catalog_rule_head_v2")
    )
    assert "primary key (product_spec_id, environment)" in v2
    assert "environment text not null default 'dev'" in v2
    assert "check (environment in ('dev', 'test', 'prod'))" in v2
    assert "active_rule_id uuid" in v2
    assert "row_version integer not null default 0" in v2
    backfill = next(
        s for s in stmts if s.startswith("insert into service_catalog_rule_head_v2")
    )
    assert (
        "select product_spec_id, 'dev', active_rule_id, row_version, updated_at "
        "from service_catalog_rule_head;" in backfill
    )
    drop = next(
        s for s in stmts if s.startswith("drop table service_catalog_rule_head;")
    )
    assert drop == "drop table service_catalog_rule_head;"
    rename = next(s for s in stmts if "rename to service_catalog_rule_head;" in s)
    assert (
        rename
        == "alter table service_catalog_rule_head_v2 rename to service_catalog_rule_head;"
    )
    # The swap statements land in order: create → backfill → drop → rename.
    order = [
        stmts.index(v2),
        stmts.index(backfill),
        stmts.index(drop),
        stmts.index(rename),
    ]
    assert order == sorted(order)


def test_sc_promotion_request_table_constraints() -> None:
    """Task 3.3: the service-catalog promotion-request table mirrors the
    product-catalog shape PLUS the source_type discriminator."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table service_catalog_promotion_request ")
    )
    lowered = _norm(stmt)
    assert (
        "source_type text not null check (source_type in ('specification', "
        "'decompositionrule'))" in lowered
    )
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
    assert "rollback_point_version_id uuid" in lowered
    assert "applied_version_id uuid" in lowered


def test_sc_promotion_family_guard_table() -> None:
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table service_catalog_promotion_family_guard ")
    )
    lowered = _norm(stmt)
    assert "family_key text primary key" in lowered
    assert "row_version integer not null default 0" in lowered


def test_sc_audit_record_table_constraints() -> None:
    """Task 3.3: the audit table's entity_type CHECK gains serviceSpecification +
    decompositionRule; same action vocabulary; NO order_id."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table service_catalog_audit_record ")
    )
    lowered = _norm(stmt)
    assert "order_id" not in lowered
    assert (
        "entity_type text not null check (entity_type in ('servicespecification', "
        "'decompositionrule', 'promotionrequest'))" in lowered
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
    assert "old_values jsonb not null default '{}'::jsonb" in lowered
    assert "recorded_at timestamptz not null default now()" in lowered


def test_sc_promotion_and_audit_indexes_are_async() -> None:
    index_statements = [
        s
        for s in _statements()
        if s.lower().startswith("create index")
        and (
            "service_catalog_promotion_request" in s.lower()
            or "service_catalog_audit_record" in s.lower()
        )
    ]
    assert len(index_statements) == 4
    targets = {_norm(s) for s in index_statements}
    assert (
        "create index async idx_sc_promotion_family_state on "
        "service_catalog_promotion_request (family_key, state);" in targets
    )
    assert (
        "create index async idx_sc_promotion_recency on "
        "service_catalog_promotion_request (family_key, target_environment, state, "
        "decided_at);" in targets
    )
    assert (
        "create index async idx_sc_audit_entity on service_catalog_audit_record "
        "(entity_type, entity_id, recorded_at);" in targets
    )
    assert (
        "create index async idx_sc_audit_actor on service_catalog_audit_record "
        "(actor_id, recorded_at);" in targets
    )


REGISTRY_MIGRATION_FILES = [
    "0055_service_catalog_archetype.sql",
    "0056_service_catalog_archetype_variant.sql",
    "0057_service_catalog_modifier.sql",
    "0058_idx_sc_archetype_status.sql",
    "0059_idx_sc_archetype_pattern.sql",
    "0060_idx_sc_variant_archetype.sql",
    "0061_idx_sc_variant_pattern.sql",
    "0062_idx_sc_modifier_status.sql",
    "0063_sc_audit_entity_type_check_drop.sql",
    "0064_sc_audit_entity_type_check_add.sql",
    "0065_sc_audit_entity_type_check_validate.sql",
    "0066_service_catalog_registry_guard.sql",
]


def test_registry_migration_files_are_contiguous_0055_0066() -> None:
    """Task 2.1: the twelve add-archetype-registry migrations land in order
    immediately after delivered 0054."""
    names = [p.name for p in _files()]
    assert names[54:] == REGISTRY_MIGRATION_FILES
    assert [int(n[:4]) for n in names[-12:]] == list(range(55, 67))


def _statement_for(prefix: str) -> str:
    matches = [s for s in _statements() if s.lower().startswith(prefix)]
    assert matches, f"no migration statement starts with {prefix!r}"
    return matches[0]


def test_sc_archetype_table_constraints() -> None:
    """Task 2.1 (design › Data model 0055): archetype definition table with a
    uuid PK, unique immutable code, bounded text columns, active-default status
    text+CHECK, typed pattern reference and jsonb applicable_modifiers (never
    indexed)."""
    lowered = _norm(_statement_for("create table service_catalog_archetype ("))
    assert "id uuid primary key default gen_random_uuid()" in lowered
    assert "code text not null check (char_length(code) between 1 and 64)" in lowered
    assert "name text not null check (char_length(name) between 1 and 256)" in lowered
    assert "description text check (char_length(description) <= 2000)" in lowered
    assert (
        "status text not null default 'active' check (status in ('active', 'retired'))"
        in lowered
    )
    assert "pattern_id uuid not null" in lowered
    assert (
        "ponr_milestone text not null check (char_length(ponr_milestone) "
        "between 1 and 200)" in lowered
    )
    assert "applicable_modifiers jsonb not null default '[]'::jsonb" in lowered
    assert "created_by text not null" in lowered
    assert "created_at timestamptz not null default now()" in lowered
    assert "updated_at timestamptz not null default now()" in lowered
    assert "constraint uq_sc_archetype_code unique (code)" in lowered


def test_sc_archetype_variant_table_constraints() -> None:
    """Task 2.1 (design › Data model 0056): child variant rows keyed per
    archetype with a non-negative ordered position, typed pattern reference and
    jsonb condition (never indexed)."""
    lowered = _norm(_statement_for("create table service_catalog_archetype_variant ("))
    assert "id uuid primary key default gen_random_uuid()" in lowered
    assert "archetype_id uuid not null" in lowered
    assert "position integer not null" in lowered
    assert "pattern_id uuid not null" in lowered
    assert (
        "ponr_milestone_override text check (char_length(ponr_milestone_override) "
        "between 1 and 200)" in lowered
    )
    assert "condition jsonb not null default '[]'::jsonb" in lowered
    assert (
        "constraint uq_sc_archetype_variant_position unique (archetype_id, position)"
        in lowered
    )
    assert (
        "constraint ck_sc_archetype_variant_position check (position >= 0)" in lowered
    )


def test_sc_modifier_table_constraints() -> None:
    """Task 2.1 (design › Data model 0057): modifier definition domain checks —
    enumerated forbids bounds, integer requires ordered bounds; code is unique
    and status is active-default text+CHECK."""
    lowered = _norm(_statement_for("create table service_catalog_modifier ("))
    assert "id uuid primary key default gen_random_uuid()" in lowered
    assert "code text not null check (char_length(code) between 1 and 64)" in lowered
    assert "name text not null check (char_length(name) between 1 and 256)" in lowered
    assert "description text check (char_length(description) <= 2000)" in lowered
    assert (
        "effect text not null check (char_length(effect) between 1 and 2000)" in lowered
    )
    assert (
        "value_type text not null check (value_type in ('enumerated', 'integer'))"
        in lowered
    )
    assert "minimum integer" in lowered
    assert "maximum integer" in lowered
    assert "allowed_values jsonb not null default '[]'::jsonb" in lowered
    assert (
        "status text not null default 'active' check (status in ('active', 'retired'))"
        in lowered
    )
    assert "created_by text not null" in lowered
    assert "created_at timestamptz not null default now()" in lowered
    assert "updated_at timestamptz not null default now()" in lowered
    assert "constraint uq_sc_modifier_code unique (code)" in lowered
    assert "constraint ck_sc_modifier_domain check (" in lowered
    assert (
        "value_type = 'enumerated' and minimum is null and maximum is null" in lowered
    )
    assert (
        "value_type = 'integer' and minimum is not null and maximum is not null"
        in lowered
    )
    assert "minimum <= maximum" in lowered


def test_sc_registry_indexes_are_async_on_typed_columns_only() -> None:
    """Task 2.1 (design › Data model 0058–0062): one ASYNC index per guarded
    typed lookup; code uses its UNIQUE constraint index; the jsonb columns
    (applicable_modifiers, condition, allowed_values) are never indexed."""
    stmts = {_norm(s) for s in _statements()}
    targets = {
        (
            "create index async idx_sc_archetype_status on "
            "service_catalog_archetype (status);"
        ),
        (
            "create index async idx_sc_archetype_pattern on "
            "service_catalog_archetype (pattern_id);"
        ),
        (
            "create index async idx_sc_variant_archetype on "
            "service_catalog_archetype_variant (archetype_id);"
        ),
        (
            "create index async idx_sc_variant_pattern on "
            "service_catalog_archetype_variant (pattern_id);"
        ),
        (
            "create index async idx_sc_modifier_status on "
            "service_catalog_modifier (status);"
        ),
    }
    registry_indexes = {
        s
        for s in stmts
        if s.startswith("create index")
        and ("service_catalog_archetype" in s or "service_catalog_modifier" in s)
    }
    assert registry_indexes == targets
    for stmt in registry_indexes:
        for jsonb_col in ("applicable_modifiers", "condition", "allowed_values"):
            assert f"({jsonb_col}" not in stmt, stmt
        assert "(code)" not in stmt, stmt


def test_sc_audit_entity_type_check_rekey() -> None:
    """Task 2.1 (design › Data model 0063–0065): drop the inline auto-named
    entity_type check, re-add it as ck_sc_audit_entity_type with archetype and
    modifier appended NOT VALID, then validate asynchronously — in that order."""
    stmts = [_norm(s) for s in _statements()]
    drop = (
        "alter table service_catalog_audit_record drop constraint "
        "service_catalog_audit_record_entity_type_check;"
    )
    # 0050's inline check is auto-named <table>_<column>_check.
    assert any(
        "entity_type text not null check (" in s
        and s.startswith("create table service_catalog_audit_record ")
        for s in stmts
    )
    assert drop in stmts
    adds = [
        s
        for s in stmts
        if s.startswith(
            "alter table service_catalog_audit_record add constraint "
            "ck_sc_audit_entity_type "
        )
    ]
    assert adds, "no ck_sc_audit_entity_type ADD CONSTRAINT statement"
    add = adds[0]
    assert (
        "check (entity_type in ('servicespecification', 'decompositionrule', "
        "'promotionrequest', 'archetype', 'modifier')) not valid;" in add
    )
    validate = (
        "alter table async service_catalog_audit_record validate constraint "
        "ck_sc_audit_entity_type;"
    )
    assert validate in stmts
    assert stmts.index(drop) < stmts.index(add) < stmts.index(validate)


def test_sc_registry_guard_table() -> None:
    """Task 2.1 (design › Data model 0066, threat-model F-1): the shared
    write-skew guard row table with guard_key PK, row_version and updated_at;
    no seed row (the first write upserts (guard_key, 1))."""
    lowered = _norm(_statement_for("create table service_catalog_registry_guard ("))
    assert "guard_key text primary key" in lowered
    assert "row_version integer not null default 0" in lowered
    assert "updated_at timestamptz not null default now()" in lowered
    assert not any(
        _norm(s).startswith("insert into service_catalog_registry_guard")
        for s in _statements()
    )


def test_registry_migrations_never_delete_definition_rows() -> None:
    """Task 2.1 (governance integrity): retire-never-delete is structural — no
    DELETE or TRUNCATE statement targets archetype, variant or modifier rows."""
    for s in _statements():
        lowered = _norm(s)
        assert not lowered.startswith("delete from service_catalog_archetype"), s
        assert not lowered.startswith("delete from service_catalog_modifier"), s
        assert not lowered.startswith("truncate "), s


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
