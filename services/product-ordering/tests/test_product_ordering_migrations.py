"""Migration tests for the product-ordering tables (tasks 2.1/2.2).

Three layers, per the tasks' verify criteria:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (uuid PKs via ``gen_random_uuid()``, ``text``+``CHECK`` enums,
   ``CREATE INDEX ASYNC``, jsonb never indexed, no interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing;
3. **The 12-month structural assertion (T-16/D5)** — no ``product_order*``
   migration declares a TTL or expiry column anywhere: the 12-month rule is
   structural, no component computes age.

Plus the ``product_ordering_outbox`` parity (task 2.2): the ``outbox/`` files
are derived from py-common's ``OUTBOX_DDL`` (table renamed per m-0027/D9),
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

#: The tables the design's data model defines (design §2 + the intake
#: routing/agreement additions, tasks 1.1 + the add-entity-audit-trail
#: ``audit_record`` trail, ADR-0021 + the customer-scoping projection
#: ``product_order_customer``, ADR-0049); the outbox
#: (``product_ordering_outbox``) lives in ``outbox/``.
EXPECTED_TABLES = {
    "product_order",
    "product_order_item",
    "product_order_item_relationship",
    "product_order_revision",
    "product_order_cancellation",
    "intake_routing_rule",
    "contracted_value_validation_rule",
    "audit_record",
    "product_order_customer",
}

#: The async index statements in ``migrations/`` (design §2 — seven delivered
#: indexes + the two rule-table ``(enabled, priority)`` indexes, task 1.1 +
#: the add-entity-audit-trail entity+time index + the add-four-date-model
#: expected-completion-date index (0027) + the two add-project-hierarchy-model
#: hierarchy indexes, 0035/0036 + the customer-scoping projection's
#: ``customer_key`` index, 0038).
EXPECTED_ASYNC_INDEXES = 14

#: The six-value order classification enum (design › Data model ›
#: product-ordering; contracts/openapi/product-ordering.yaml).
EXPECTED_CLASSIFICATIONS = (
    "umbrella",
    "umbrellaRevision",
    "child",
    "childRevision",
    "transactional",
    "transactionalRevision",
)

#: The order states the CHECK enum must cover (design §3.1 — the full 11-state
#: set; no aging/TTL/expiry exists anywhere, D5).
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


def test_order_state_check_covers_the_full_11_state_set() -> None:
    order = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_order ")
    )
    lowered = " ".join(order.lower().split())
    for state in EXPECTED_STATES:
        # The enum values are case-sensitive ('inProgress'); check the raw
        # statement for the exact quoted state.
        assert f"'{state}'" in order, f"state {state!r} missing from the CHECK enum"
    assert "check (state in (" in lowered


def test_order_external_id_is_unique_and_nullable() -> None:
    """The cross-entry natural-key guard (D3): UNIQUE(external_id), nullable
    (UNIQUE allows multiple NULLs — a keyless order never collides)."""
    order = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_order ")
    )
    lowered = " ".join(order.lower().split())
    assert "unique (external_id)" in lowered
    # nullable: no NOT NULL on the external_id column
    column_line = next(
        line for line in order.splitlines() if line.strip().startswith("external_id")
    )
    assert "not null" not in column_line.lower()


def test_item_key_unique_per_order_and_action_check() -> None:
    item = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_order_item ")
    )
    lowered = " ".join(item.lower().split())
    assert "unique (order_id, item_key)" in lowered
    assert "action in ('add', 'modify', 'delete', 'nochange')" in lowered


def test_relationship_uq_and_self_check() -> None:
    rel = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_order_item_relationship ")
    )
    lowered = " ".join(rel.lower().split())
    assert "unique (order_id, item_id, related_item_id, relationship_type)" in lowered
    assert "check (item_id <> related_item_id)" in lowered


def test_revision_uq_leads_with_original_order() -> None:
    rev = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_order_revision ")
    )
    lowered = " ".join(rev.lower().split())
    assert "unique (original_order_id, revision_order_id)" in lowered


def test_cancellation_task_state_check() -> None:
    cancel = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create table product_order_cancellation ")
    )
    lowered = " ".join(cancel.lower().split())
    assert "check (state in ('acknowledged', 'inprogress', 'done'))" in lowered
    assert "ponr_report jsonb" in lowered


def test_foreign_keys_are_plain_references_without_cascade() -> None:
    """design §2: plain ``REFERENCES`` without ``ON DELETE CASCADE``."""
    all_sql = " ".join(_statements()).lower()
    assert "references product_order(id)" in all_sql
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
        # Only the indexed column list (inside the parentheses) is checked —
        # index/table names may legitimately contain a column-name fragment.
        columns = lowered[lowered.rfind("(") + 1 : lowered.rfind(")")]
        for jsonb_col in (
            "order_payload",
            "item_payload",
            "ponr_report",
            "condition",
            "ordered_value",
            "contracted_value",
            "contracted_value_validation",
            # add-entity-audit-trail: the never-queried value maps.
            "old_values",
            "new_values",
            "context",
        ):
            assert jsonb_col not in columns, f"{jsonb_col} must never be indexed"


def test_dsql_unsupported_syntax_absent() -> None:
    all_sql = " ".join(_statements()).lower()
    assert "create type" not in all_sql  # enums are text + CHECK
    assert "truncate" not in all_sql
    assert "temporary" not in all_sql
    assert "create extension" not in all_sql


def test_uuid_primary_keys_use_gen_random_uuid() -> None:
    """Every uuid-keyed table uses ``gen_random_uuid()``. The projection
    ``product_order_customer`` is the documented exception (ADR-0049): it has
    a composite PK ``(product_order_id, customer_key)`` and no ``id`` column —
    asserted by ``test_product_order_customer_table_shape``."""
    for stmt in _statements():
        if stmt.lower().startswith("create table ") and not stmt.lower().startswith(
            "create table product_order_customer "
        ):
            assert "uuid primary key default gen_random_uuid()" in stmt.lower(), stmt


# --------------------------------------------------------------------------
# 1b. The intake routing / agreement additions (tasks 1.1)
# --------------------------------------------------------------------------


def _statement_starting_with(prefix: str) -> str:
    prefix = " ".join(prefix.lower().split())
    for stmt in _statements():
        if " ".join(stmt.lower().split()).startswith(prefix):
            return stmt
    raise AssertionError(f"no migration statement starts with {prefix!r}")


def test_intake_routing_rule_shape() -> None:
    """design › Data model: text+CHECK enum for target_path, jsonb condition
    (opaque), typed enabled/priority, condition_version, seeded flag."""
    stmt = _statement_starting_with("create table intake_routing_rule ")
    lowered = " ".join(stmt.lower().split())
    assert "check (target_path in ('transactional', 'agreement'))" in lowered
    assert "condition jsonb not null" in lowered
    assert "enabled boolean not null default true" in lowered
    assert "priority integer not null" in lowered
    assert "condition_version text not null default '1.0'" in lowered
    assert "seeded boolean not null default false" in lowered


def test_contracted_value_validation_rule_shape() -> None:
    stmt = _statement_starting_with("create table contracted_value_validation_rule ")
    lowered = " ".join(stmt.lower().split())
    assert "check (comparison in ('lte', 'gte', 'eq', 'between', 'in'))" in lowered
    assert "ordered_value jsonb not null" in lowered
    assert "contracted_value jsonb not null" in lowered
    assert "enabled boolean not null default true" in lowered
    assert "priority integer not null" in lowered
    assert "seeded boolean not null default false" in lowered


def test_rule_tables_have_enabled_priority_async_indexes() -> None:
    indexes = [
        stmt for stmt in _statements() if stmt.lower().startswith("create index")
    ]
    routing = [s for s in indexes if "intake_routing_rule" in s]
    validation = [s for s in indexes if "contracted_value_validation_rule" in s]
    assert len(routing) == 1 and "(enabled, priority)" in routing[0]
    assert len(validation) == 1 and "(enabled, priority)" in validation[0]


def test_product_order_intake_additions() -> None:
    """0015 adds the four intake columns (one multi-action ALTER); 0018 adds
    the intake_path CHECK NOT VALID; 0019 validates it asynchronously."""
    alter = _statement_starting_with("alter table product_order add column")
    lowered = " ".join(alter.lower().split())
    for column in (
        "agreement_reference_id text",
        "agreement_reference_href text",
        "intake_path text",
        "contracted_value_validation jsonb",
    ):
        assert column in lowered, column
    assert "add constraint ck_product_order_intake_path" in (
        _statement_starting_with("alter table product_order add constraint").lower()
    )
    not_valid = _statement_starting_with("alter table product_order add constraint")
    assert "not valid" in not_valid.lower()
    # RC-IA-2: the DSQL grammar places ASYNC before the table name —
    # ``ALTER TABLE ASYNC name VALIDATE CONSTRAINT …`` (the hub's 0015 form).
    validate = _statement_starting_with("alter table async product_order validate")
    assert "ck_product_order_intake_path" in validate
    # The invalid post-table-name placement must never reappear.
    assert "alter table product_order async validate" not in (
        " ".join(_statements()).lower()
    )


# --------------------------------------------------------------------------
# 2. The 12-month structural assertion (task 2.1 verify; T-16/D5)
# --------------------------------------------------------------------------


def test_no_ttl_or_expiry_column_in_any_migration() -> None:
    """The 12-month rule is structural: no ``product_order*`` migration
    declares a TTL, expiry, aging or closure column anywhere (D5)."""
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
            "12-month rule is structural (D5); no migration may age orders out"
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
# 4. product_ordering_outbox parity with py-common's OUTBOX_DDL (task 2.2)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement with
    the table renamed ``outbox`` → ``product_ordering_outbox`` — statement for
    statement, so the custom resource's bundled copy stays faithful to
    py-common's contract (the ``product_catalog_outbox`` precedent)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "product_ordering_outbox")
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
    expected = altered.replace("outbox", "product_ordering_outbox")
    body = _strip_comments(files[0].read_text(encoding="utf-8"))
    assert body != expected, "the parity comparison must detect an altered statement"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"
        assert body.endswith(";")


def test_installed_base_columns_are_nullable_text_on_product_order_item() -> None:
    """add-installed-base-read-and-adopt task 2.3: the four nullable
    installed-base columns on ``product_order_item`` — text, not a foreign key
    (the entry lives in another component's source of truth; the
    ``product_specification_id`` precedent), no index (retrieval is always via
    the order item)."""
    all_sql = " ".join(_statements())
    lowered = " ".join(all_sql.lower().split())
    for column in (
        "installed_base_entry_id",
        "installed_base_inventory_type",
        "installed_base_source_system",
    ):
        assert f"alter table product_order_item add column {column} text;" in lowered, (
            f"{column} missing"
        )
    assert (
        "alter table product_order_item add column installed_base_read_at "
        "timestamptz;" in lowered
    )
    # No FK and no index on the new columns (scoped to the installed-base
    # statements — the hierarchy parent_order_id FK is a separate column).
    installed_base_sql = " ".join(
        stmt for stmt in _statements() if "installed_base" in stmt.lower()
    ).lower()
    assert "foreign key" not in installed_base_sql
    assert "references" not in installed_base_sql
    index_statements = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(("create index", "create unique index"))
    ]
    for stmt in index_statements:
        assert "installed_base" not in stmt


def test_product_order_expected_completion_date_is_nullable_without_default() -> None:
    """add-four-date-model task 2.1 (req: product-ordering › The product order
    carries a settable expected completion date): 0026 adds one nullable
    ``timestamptz`` column with no ``DEFAULT`` (DSQL rejects ``NOT NULL`` and
    ``DEFAULT`` on ``ALTER TABLE ADD COLUMN`` — lazy backfill)."""
    alter = _statement_starting_with(
        "alter table product_order add column expected_completion_date"
    )
    lowered = " ".join(alter.lower().split())
    assert lowered == (
        "alter table product_order add column expected_completion_date timestamptz;"
    )
    assert "not null" not in lowered
    assert "default" not in lowered


def test_product_order_expected_completion_date_index_is_async() -> None:
    """add-four-date-model task 2.1: 0027 adds the ASYNC index on the new typed
    column (``expected_completion_date`` is the filterable/sortable column and
    cannot live in jsonb)."""
    index = _statement_starting_with(
        "create index async product_order_expected_completion_date_idx"
    )
    lowered = " ".join(index.lower().split())
    assert lowered == (
        "create index async product_order_expected_completion_date_idx "
        "on product_order (expected_completion_date);"
    )


def test_audit_record_table_shape_and_check_vocabularies() -> None:
    """add-entity-audit-trail (design › Data model / D1 / ADR-0021): the
    ``audit_record`` table — typed columns for every filtered or sorted field,
    the three text + CHECK enums, the never-queried jsonb value maps, the
    ``recorded_at`` sort key, and **no foreign keys** (a reject entry
    references an order that was never stored; DSQL FK violations are
    non-retryable — the trail must never fail a state change)."""
    audit = _statement_starting_with("create table audit_record ")
    lowered = " ".join(audit.lower().split())
    # Typed columns (DSQL rule 5 — jsonb is not indexable).
    for column in (
        "entity_type text not null",
        "entity_id text not null",
        "order_id uuid",
        "action text not null",
        "actor_id text not null",
        "actor_type text not null",
        "correlation_id text not null",
        "old_values jsonb not null default '{}'",
        "new_values jsonb not null default '{}'",
        "context jsonb not null default '{}'",
        "recorded_at timestamptz not null default now()",
    ):
        assert column in lowered, f"column {column!r} missing from the audit table"
    # The three CHECK enums (the product-ordering vocabularies).
    assert "check (entity_type in ('productorder','productorderitem'))" in lowered
    assert "check (action in ('create','update','statechange','revise','reject'))" in (
        lowered
    )
    assert "check (actor_type in ('human','system','agent'))" in lowered
    # No foreign keys (design › Data model).
    assert "references" not in lowered, "the audit table must have no foreign keys"
    assert "foreign key" not in lowered


def test_audit_record_entity_index_is_async_on_the_entity_time_key() -> None:
    """design › Data model / Q7: the ``(entity_type, entity_id, recorded_at)``
    ASYNC index serves every spec'd product-ordering audit query; no DESC on
    the index key (m-0756)."""
    index = _statement_starting_with("create index async audit_record_entity_idx")
    lowered = " ".join(index.lower().split())
    assert lowered.startswith("create index async")
    assert "on audit_record (entity_type, entity_id, recorded_at)" in lowered
    assert " desc" not in lowered


# --------------------------------------------------------------------------
# 5. Hierarchy migrations (add-project-hierarchy-model, task 1.2; blocker D1)
# --------------------------------------------------------------------------

#: The nine hierarchy migration versions, in application order.
HIERARCHY_VERSIONS = (
    "0028_product_order_classification_column",
    "0029_product_order_parent_order_id",
    "0030_product_order_project_external_id",
    "0031_ck_product_order_classification",
    "0032_fk_product_order_parent_order",
    "0033_validate_ck_product_order_classification",
    "0034_validate_fk_product_order_parent_order",
    "0035_idx_product_order_parent",
    "0036_idx_product_order_classification",
)


def _statement_for_version(version: str) -> str:
    for path in _migration_files():
        if path.stem == version:
            return _strip_comments(path.read_text(encoding="utf-8"))
    raise AssertionError(f"no migration file for version {version!r}")


def _normalized(statement: str) -> str:
    return " ".join(statement.lower().split())


def test_hierarchy_columns_are_added_plainly_without_inline_constraints() -> None:
    """DSQL rule (blocker D1; ALTER TABLE supported syntax): ``ADD COLUMN``
    carries no inline column constraint — a CHECK/FK/NOT NULL/DEFAULT on
    ``ADD COLUMN`` is rejected with SQLSTATE 0A000. The three hierarchy columns
    are added plain and nullable; their constraints follow in 0031/0032."""
    expected = {
        "0028_product_order_classification_column": "order_classification text",
        "0029_product_order_parent_order_id": "parent_order_id uuid",
        "0030_product_order_project_external_id": "project_external_id text",
    }
    for version, column in expected.items():
        lowered = _normalized(_statement_for_version(version))
        assert lowered == f"alter table product_order add column {column};", lowered
    # No ADD COLUMN anywhere in the component carries an inline constraint.
    for path in _migration_files():
        lowered = _normalized(_strip_comments(path.read_text(encoding="utf-8")))
        if lowered.startswith("alter table product_order add column"):
            for forbidden in (
                "constraint",
                " check",
                " references",
                " not null",
                " default",
            ):
                assert forbidden not in lowered, (
                    f"{path.name}: inline {forbidden.strip()!r} on ADD COLUMN — "
                    "DSQL rejects it with 0A000"
                )


def test_classification_check_is_not_valid_then_validated_async() -> None:
    """0031 adds the six-value enum CHECK with ``NOT VALID`` as a suffix after
    the constraint definition (m-2538); 0033 validates it with the
    DSQL-supported ``ALTER TABLE ASYNC ... VALIDATE CONSTRAINT`` (0018/0019
    precedent)."""
    check = _normalized(_statement_for_version("0031_ck_product_order_classification"))
    assert check.startswith(
        "alter table product_order add constraint "
        "ck_product_order_classification check (order_classification in ("
    )
    assert check.endswith(")) not valid;")
    assert "not valid check" not in check
    raw = " ".join(
        _statement_for_version("0031_ck_product_order_classification").split()
    )
    assert re.findall(r"'([^']+)'", raw) == list(EXPECTED_CLASSIFICATIONS)
    validation = _normalized(
        _statement_for_version("0033_validate_ck_product_order_classification")
    )
    assert validation == (
        "alter table async product_order validate constraint "
        "ck_product_order_classification;"
    )
    assert "alter table product_order async" not in validation


def test_parent_order_fk_is_same_component_not_valid_then_validated_async() -> None:
    """0032 adds the same-component parent FK with ``NOT VALID``; 0034
    validates it asynchronously. Existing rows are NULL, so validation always
    succeeds (the columns are nullable — see test 1)."""
    fk = _normalized(_statement_for_version("0032_fk_product_order_parent_order"))
    assert fk == (
        "alter table product_order add constraint fk_product_order_parent_order "
        "foreign key (parent_order_id) references product_order(id) not valid;"
    )
    validation = _normalized(
        _statement_for_version("0034_validate_fk_product_order_parent_order")
    )
    assert validation == (
        "alter table async product_order validate constraint "
        "fk_product_order_parent_order;"
    )


def test_no_cross_component_foreign_key_exists() -> None:
    """design › Data model: each component owns its tables — product-ordering
    stores ``project_external_id`` as typed text, never an FK into
    project-management. Every REFERENCES target is a product-ordering table."""
    targets: set[str] = set()
    for stmt in _statements():
        targets.update(
            match.lower()
            for match in re.findall(r"\breferences\s+([a-z_][a-z0-9_]*)", stmt.lower())
        )
    assert targets == {"product_order", "product_order_item"}
    all_sql = _normalized(" ".join(_statements()))
    assert "references project_external_id" not in all_sql
    assert "references project_customer_project" not in all_sql


def test_hierarchy_async_indexes_serve_the_rollup_and_classification_reads() -> None:
    """0035 is the composite ``(parent_order_id, order_classification)`` index
    that serves the roll-up child load
    ``WHERE parent_order_id = ? AND order_classification = 'child'``; 0036 is
    the classification-only index. Both are ``CREATE INDEX ASYNC``."""
    parent = _normalized(_statement_for_version("0035_idx_product_order_parent"))
    assert parent == (
        "create index async product_order_parent_idx on product_order "
        "(parent_order_id, order_classification);"
    )
    classification = _normalized(
        _statement_for_version("0036_idx_product_order_classification")
    )
    assert classification == (
        "create index async product_order_classification_idx on product_order "
        "(order_classification);"
    )
    # The roll-up key leads so the equality predicate on parent_order_id
    # selects the child rows through the composite index.
    assert parent.index("parent_order_id") < parent.index("order_classification")


def test_hierarchy_migrations_apply_in_dependency_order() -> None:
    """Columns before their constraints, constraints before their async
    validations, validations before the indexes that touch the columns."""
    stems = [path.stem for path in _migration_files()]
    positions = [stems.index(version) for version in HIERARCHY_VERSIONS]
    assert positions == sorted(positions)
    assert len(HIERARCHY_VERSIONS) == 9


# --------------------------------------------------------------------------
# 6. Customer-scoping projection (scope-order-reads-to-assigned-customers,
#    task 2.1; ADR-0049; design › Data model §§1–2)
# --------------------------------------------------------------------------

#: The four projection migration versions, in application order.
CUSTOMER_PROJECTION_VERSIONS = (
    "0037_product_order_customer",
    "0038_idx_product_order_customer_customer_idx",
    "0039_backfill_product_order_customer",
    "0040_backfill_product_order_customer_revisions",
)

#: The service-ordering migrations directory (read-only sibling check: the
#: projection is product-ordering-owned and adds no service-ordering migration).
SERVICE_ORDERING_MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[2] / "service-ordering" / "migrations"
)


def test_product_order_customer_table_shape() -> None:
    """0037: composite PK ``(product_order_id, customer_key)``, plain FK to
    ``product_order`` without cascade, ``inherited`` provenance flag, an
    informational ``created_at`` and no ``id`` column (ADR-0049)."""
    table = _normalized(_statement_for_version("0037_product_order_customer"))
    assert table.startswith("create table product_order_customer (")
    for column in (
        "product_order_id uuid not null references product_order(id)",
        "customer_key text not null",
        "inherited boolean not null default false",
        "created_at timestamptz not null default now()",
        "primary key (product_order_id, customer_key)",
    ):
        assert column in table, f"column/constraint {column!r} missing"
    assert "uuid primary key default gen_random_uuid()" not in table
    assert " id " not in table  # no surrogate ``id`` column
    assert "on delete cascade" not in table
    assert "if not exists" not in table  # plain CREATE TABLE (component convention)


def test_product_order_customer_index_is_async_on_customer_key() -> None:
    """0038: the only index on the projection — ``CREATE INDEX ASYNC`` on
    ``customer_key`` (DSQL rule 6, separate file, never DESC, never jsonb)."""
    index = _normalized(
        _statement_for_version("0038_idx_product_order_customer_customer_idx")
    )
    assert index == (
        "create index async product_order_customer_customer_idx "
        "on product_order_customer (customer_key);"
    )
    assert "desc" not in index
    assert "jsonb" not in index
    projection_indexes = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(("create index", "create unique index"))
        and "product_order_customer" in stmt.lower()
    ]
    assert len(projection_indexes) == 1


def test_customer_projection_migrations_apply_in_version_order() -> None:
    """0037–0040 are the last four migrations, in application order."""
    stems = [path.stem for path in _migration_files()]
    assert stems[-4:] == list(CUSTOMER_PROJECTION_VERSIONS)
    positions = [stems.index(version) for version in CUSTOMER_PROJECTION_VERSIONS]
    assert positions == sorted(positions)
    assert positions == [
        len(stems) - 4,
        len(stems) - 3,
        len(stems) - 2,
        len(stems) - 1,
    ]


def test_backfill_statements_are_dml_only_idempotent_and_guarded() -> None:
    """0039/0040 are DML-only (0039 is a bare ``INSERT … SELECT``; 0040 is
    ``WITH own AS (…) INSERT INTO product_order_customer … SELECT``), idempotent
    (``ON CONFLICT DO NOTHING``), guarded against malformed payloads
    (``jsonb_typeof`` + ``'[]'::jsonb`` + non-object element skip), mirror
    ``validation.customer_party_ids`` case by case, and carry no ``%`` (static
    SQL only, DSQL rule 10)."""
    own = _normalized(_statement_for_version("0039_backfill_product_order_customer"))
    inherited = _normalized(
        _statement_for_version("0040_backfill_product_order_customer_revisions")
    )
    assert own.startswith("insert into product_order_customer")
    assert inherited.startswith("with own as (")
    for version, stmt in (
        ("0039_backfill_product_order_customer", own),
        ("0040_backfill_product_order_customer_revisions", inherited),
    ):
        assert "insert into product_order_customer" in stmt, version
        assert not stmt.startswith(("create ", "alter ", "drop ")), version
        assert "on conflict (product_order_id, customer_key) do nothing" in stmt
        assert "jsonb_array_elements" in stmt
        assert "jsonb_typeof" in stmt
        assert "'[]'::jsonb" in stmt
        assert "select distinct" in stmt
        assert "%" not in stmt
        assert "create type" not in stmt
        assert "truncate" not in stmt
        assert "temporary" not in stmt
        assert "recursive" not in stmt
        assert _statement_for_version(version).count(";") == 1
        # Mirrors validation.customer_party_ids case by case.
        assert "entry->>'role' = 'customer'" in stmt
        assert "jsonb_typeof(entry) = 'object'" in stmt
        assert "jsonb_typeof(entry->'partyorpartyrole') = 'object'" in stmt
        assert "jsonb_typeof(entry->'partyorpartyrole'->'id') = 'string'" in stmt
        assert "jsonb_typeof(entry->'id') = 'string'" in stmt
        assert "<> ''" in stmt


def test_own_reference_backfill_inserts_own_non_inherited_rows() -> None:
    """0039 backfills each order's own references only (``inherited = false``)
    from ``product_order.order_payload`` via a guarded JSON array expansion."""
    stmt = _normalized(_statement_for_version("0039_backfill_product_order_customer"))
    assert "from product_order po" in stmt
    assert "cross join lateral jsonb_array_elements(" in stmt
    assert " as e(entry)" in stmt
    assert ", false" in stmt
    assert "not exists" not in stmt


def test_revision_backfill_is_bounded_to_four_hops_and_zero_row_only() -> None:
    """0040 walks ``product_order_revision`` with non-recursive CTEs capped at
    4 hops to the nearest own-reference ancestor and copies only to revisions
    that currently have zero projection rows (``inherited = true``)."""
    stmt = _normalized(
        _statement_for_version("0040_backfill_product_order_customer_revisions")
    )
    assert "with own as (" in stmt
    for hop in ("hop1", "hop2", "hop3", "hop4"):
        assert f"{hop} as (" in stmt, hop
    assert "hop5" not in stmt
    assert "union all" in stmt
    assert "nearest as (" in stmt
    assert "c2.depth < c.depth" in stmt
    assert "where not exists (" in stmt
    assert "from product_order_customer x" in stmt
    assert "select distinct n.product_order_id, n.customer_key, true" in stmt
    assert "from product_order_revision pr" in stmt


def test_projection_backfill_rerun_is_a_noop() -> None:
    """Idempotence: 0039/0040 apply once in version order, their
    ``INSERT … SELECT`` statements never re-execute on a second ``migrate``
    call, and the SQL itself is guarded by ``ON CONFLICT DO NOTHING``."""
    conn = FakeExecutor(
        index_job_ids=[f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    )
    applied_first = migrate(conn, MIGRATIONS_DIR)
    assert "0039_backfill_product_order_customer" in applied_first
    assert "0040_backfill_product_order_customer_revisions" in applied_first
    executed_after_first = len(conn.executed)
    applied_second = migrate(conn, MIGRATIONS_DIR)
    assert applied_second == []
    rerun = [sql for sql, _ in conn.executed[executed_after_first:]]
    assert not [sql for sql in rerun if "product_order_customer" in sql], (
        "the projection backfill must not re-execute on a second migrate run"
    )


def test_no_service_ordering_migration_is_added() -> None:
    """``service-ordering`` is read-only on ``product_order_customer``
    (ADR-0049): its 12-file migration set is unchanged and never names the
    projection table."""
    files = sorted(SERVICE_ORDERING_MIGRATIONS_DIR.glob("*.sql"))
    assert len(files) == 12
    assert files[-1].stem == "0012_idx_service_order_revision_revision_order"
    for path in files:
        assert "product_order_customer" not in path.read_text(encoding="utf-8")
