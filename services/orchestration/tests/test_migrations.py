"""Migration tests for the orchestration tables (tasks 2.1/2.2).

Four layers, per the tasks' verify criteria:

1. **Schema-assertion checks** — every migration file is one DSQL-conformant
   DDL statement (uuid PKs via ``gen_random_uuid()``, ``text``+``CHECK``
   enums, ``CREATE INDEX ASYNC`` throughout, **no ``DESC`` on index keys**
   (m-0756), jsonb never indexed, no interpolation); the CHECK enums cover
   the full state sets, every filtered/sorted field is a typed column, and
   both unique constraints exist (the plain ``UNIQUE (service_order_id)``
   on the plan — m-1119 — and the ``(plan_id, revision_ref)`` dedupe
   backstop), plus the genuinely partial fallout unique index;
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing;
3. **No TTL/expiry anywhere** — the 12-month rule is structural (an order
   open over a year keeps progressing; no component ages rows out).

The ``orchestration_outbox`` parity (task 2.2) lives in
``test_outbox_parity.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"

#: The six ``orchestration_``-prefixed tables the design's data model
#: defines; the seventh (``orchestration_outbox``) lives in ``outbox/``.
#: ``orchestration_audit_record`` is the add-entity-audit-trail trail (D1 /
#: ADR-0021).
EXPECTED_TABLES = {
    "orchestration_plan",
    "orchestration_plan_item",
    "orchestration_fallout_task",
    "orchestration_plan_revision",
    "orchestration_order_status",
    "orchestration_audit_record",
}

#: The twenty async index statements in ``migrations/`` (design › Data
#: model: 13 plain + 2 unique, plus the two add-entity-audit-trail indexes —
#: the entity+time index and the order-filtered index — plus
#: add-four-date-model's three (0042–0044): the SLA-basis-date index, the
#: derived-status index and the product-order-item index).
EXPECTED_ASYNC_INDEXES = 20

#: The twelve orchestration audit actions (design › D7 + the LLD's ``cancel``
#: refinement) the ``action`` CHECK enum must cover.
EXPECTED_AUDIT_ACTIONS = (
    "stateChange",
    "retry",
    "skip",
    "compensate",
    "cancel",
    "jeopardyRaised",
    "jeopardyCleared",
    "revisionUntouched",
    "revisionAdded",
    "revisionAmended",
    "revisionCancelled",
    "revisionRejected",
)

#: The seven plan states the CHECK enum must cover (design › Data model).
EXPECTED_PLAN_STATES = (
    "active",
    "hold",
    "completed",
    "partial",
    "failed",
    "cancelling",
    "cancelled",
)

#: The eleven plan-item states (design › Data model / D2/D3).
EXPECTED_ITEM_STATES = (
    "pending",
    "running",
    "waiting",
    "completed",
    "failed",
    "fallout",
    "skipped",
    "compensating",
    "compensated",
    "cancelled",
    "rolled_over",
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
        if stmt.lower().startswith(f"create table if not exists {name} ")
    )


# --------------------------------------------------------------------------
# 1. Schema-assertion checks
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
            name = stmt.split("(", 1)[0].split()[-1].strip()
            created.add(name)
    assert created == EXPECTED_TABLES


def test_plan_state_check_covers_the_full_7_state_set() -> None:
    plan = _table_statement("orchestration_plan")
    lowered = " ".join(plan.lower().split())
    for state in EXPECTED_PLAN_STATES:
        assert f"'{state}'" in plan, f"state {state!r} missing from the CHECK enum"
    assert "check (state in (" in lowered


def test_plan_carries_the_m1119_plain_unique_and_typed_columns() -> None:
    """m-1119: plain ``UNIQUE (service_order_id)`` — NOT the HLD's partial
    unique index. ``generation``/``jeopardy``/``hold_reason``/
    ``cancellation_ref``/``last_applied_revision_ref`` are typed columns."""
    plan = _table_statement("orchestration_plan")
    lowered = " ".join(plan.lower().split())
    assert "unique (service_order_id)" in lowered
    assert "where" not in lowered.split("unique (service_order_id)")[1], (
        "the plan unique constraint must be plain (m-1119), not partial"
    )
    for column in (
        "generation integer not null default 1",
        "jeopardy boolean not null default false",
        "hold_reason text",
        "cancellation_ref text",
        "last_applied_revision_ref text",
    ):
        assert column in lowered, f"column {column!r} missing from orchestration_plan"


def test_item_state_check_covers_the_full_11_state_set() -> None:
    item = _table_statement("orchestration_plan_item")
    lowered = " ".join(item.lower().split())
    for state in EXPECTED_ITEM_STATES:
        assert f"'{state}'" in item, f"state {state!r} missing from the CHECK enum"
    assert "check (state in (" in lowered


def test_item_typed_filter_and_sort_columns() -> None:
    """design › Data model: every filtered/sorted field is a typed column
    (DSQL rule 5 — jsonb is not indexable); ``depends_on``/``external_refs``/
    ``resume_state`` stay opaque jsonb; the execution-tracking columns exist;
    ``input_fingerprint`` is the dedicated build-time fingerprint column
    (m-1166 — NOT the ``resume_state`` slot)."""
    item = _table_statement("orchestration_plan_item")
    lowered = " ".join(item.lower().split())
    for column in (
        "plan_id uuid not null",
        "service_order_id text not null",
        "product_order_id text not null",
        "site_id text",
        "input_fingerprint text",
        "due_date timestamptz",
        "jeopardy boolean not null default false",
        "state text not null default 'pending'",
        "ponr boolean not null default false",
        "past_ponr boolean not null default false",
        "attempt integer not null default 1",
        "execution_generation integer not null default 1",
        "started_execution_generation integer",
        "started_attempt integer",
        "execution_arn text",
        "execution_name text",
        "callback_id text",
        "depends_on jsonb not null default '[]'",
        "external_refs jsonb not null default '{}'",
        "resume_state jsonb",
    ):
        assert column in lowered, (
            f"column {column!r} missing from orchestration_plan_item"
        )


def test_fallout_task_checks_and_partial_unique_index() -> None:
    """One open task per item — the genuinely partial unique index
    (``WHERE state = 'open'``); ``state``/``last_action`` CHECK enums."""
    fallout = _table_statement("orchestration_fallout_task")
    lowered = " ".join(fallout.lower().split())
    assert "check (state in ('open','resolved','cancelled'))" in lowered
    assert "check (last_action in ('retry','skip','compensate','cancel'))" in lowered
    assert "payload jsonb not null default '{}'" in lowered
    partial = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create unique index async")
        and "orchestration_fallout_task_open_uk" in stmt.lower()
    ]
    assert len(partial) == 1
    assert "where state = 'open'" in " ".join(partial[0].lower().split())


def test_revision_unique_ref_and_outcome_check() -> None:
    """The ``(plan_id, revision_ref)`` unique index is the revision-dedupe
    backstop; ``outcome`` is a CHECK enum; ``diff``/``rejection_report``
    are opaque jsonb."""
    rev = _table_statement("orchestration_plan_revision")
    lowered = " ".join(rev.lower().split())
    assert "check (outcome in ('applied','rejected'))" in lowered
    assert "diff jsonb not null" in lowered
    assert "rejection_report jsonb" in lowered
    unique = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("create unique index async")
        and "orchestration_plan_revision_ref_uk" in stmt.lower()
    ]
    assert len(unique) == 1
    assert "on orchestration_plan_revision (plan_id, revision_ref)" in " ".join(
        unique[0].lower().split()
    )


def test_order_status_typed_rollup_counters() -> None:
    status = _table_statement("orchestration_order_status")
    lowered = " ".join(status.lower().split())
    assert "product_order_id text primary key" in lowered
    assert "check (state in (" in lowered
    for state in EXPECTED_PLAN_STATES:
        assert f"'{state}'" in status
    for counter in (
        "items_total integer not null default 0",
        "items_completed integer not null default 0",
        "items_running integer not null default 0",
        "items_pending integer not null default 0",
        "items_failed integer not null default 0",
        "jeopardy boolean not null default false",
        "last_signal text",
        "last_reported_at timestamptz",
    ):
        assert counter in lowered, (
            f"column {counter!r} missing from orchestration_order_status"
        )


def test_audit_record_table_shape_and_check_vocabularies() -> None:
    """add-entity-audit-trail (design › Data model / D1 / ADR-0021): the
    ``orchestration_audit_record`` table — typed columns for every filtered
    or sorted field, the three text + CHECK enums (the action CHECK carrying
    the 12-value vocabulary INCLUDING ``cancel``), the never-queried jsonb
    value maps, the ``recorded_at`` sort key, and **no foreign keys** (the
    trail must stay independently appendable)."""
    audit = _table_statement("orchestration_audit_record")
    lowered = " ".join(audit.lower().split())
    # Typed columns (DSQL rule 5 — jsonb is not indexable).
    for column in (
        "entity_type text not null",
        "entity_id text not null",
        "order_id text",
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
    # The three CHECK enums.
    assert "check (entity_type in ('plan','planitem'))" in lowered
    assert "check (actor_type in ('human','system','agent'))" in lowered
    for action in EXPECTED_AUDIT_ACTIONS:
        assert f"'{action}'" in audit, f"action {action!r} missing from the CHECK enum"
    assert "check (action in (" in lowered
    # No foreign keys (design › Data model).
    assert "references" not in lowered, "the audit table must have no foreign keys"
    assert "foreign key" not in lowered


def test_audit_record_has_no_foreign_keys_in_any_migration() -> None:
    """The audit table is independently appendable — no migration adds an FK
    to it or from it (a reject entry references an order that was never
    stored; DSQL FK violations are non-retryable)."""
    # The audit table statement itself carries no REFERENCES (checked above);
    # no other statement references the audit table either.
    audit_references = [
        stmt
        for stmt in _statements()
        if "orchestration_audit_record" in stmt.lower()
        and not stmt.lower().startswith("create table")
        and not stmt.lower().startswith("create index")
    ]
    assert audit_references == []


def test_plan_item_carries_the_nullable_input_values_column() -> None:
    """add-entity-audit-trail (design › Data model / Q1 resolution, m-1555
    item 3): ``orchestration_plan_item.input_values`` is a **nullable** jsonb
    column with **no DEFAULT** (no back-fill exists per the proposal —
    pre-existing rows read ``{}`` old values with ``oldValuesRecorded:
    false``). It is never indexed (jsonb)."""
    item = _table_statement("orchestration_plan_item")
    assert "input_values jsonb" not in " ".join(item.lower().split()), (
        "input_values is added by ALTER (0024), not the CREATE TABLE"
    )
    alter = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("alter table orchestration_plan_item")
        and "add column input_values" in stmt.lower()
    )
    lowered = " ".join(alter.lower().split()).rstrip(";")
    assert (
        lowered == "alter table orchestration_plan_item add column input_values jsonb"
    )
    # No DEFAULT / NOT NULL — nullable, no back-fill.
    assert "default" not in lowered
    assert "not null" not in lowered
    # The column is never indexed.
    for stmt in _statements():
        if stmt.lower().startswith(("create index", "create unique index")):
            assert "input_values" not in stmt.lower(), (
                "input_values must never be indexed"
            )


def test_foreign_keys_are_plain_references_without_cascade() -> None:
    """design › Data model: plain ``REFERENCES`` without ``ON DELETE CASCADE``."""
    all_sql = " ".join(_statements()).lower()
    assert "references orchestration_plan (id)" in all_sql
    assert "references orchestration_plan_item (id)" in all_sql
    assert "on delete cascade" not in all_sql


def test_every_index_is_async_never_desc_and_never_touches_jsonb() -> None:
    """m-0756: no ``DESC`` on index keys (an ascending B-tree serves
    ``ORDER BY … DESC`` via backward scan); jsonb is never indexed."""
    index_statements = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(("create index", "create unique index"))
    ]
    assert len(index_statements) == EXPECTED_ASYNC_INDEXES
    for stmt in index_statements:
        lowered = " ".join(stmt.lower().split())
        assert lowered.startswith(
            ("create index async", "create unique index async")
        ), stmt
        assert " desc" not in lowered, f"no DESC on index keys (m-0756): {stmt}"
        assert "jsonb" not in lowered, "jsonb must never be indexed"
        for jsonb_col in (
            "depends_on",
            "external_refs",
            "resume_state",
            "payload",
            "diff",
            "rejection_report",
        ):
            assert jsonb_col not in lowered, f"{jsonb_col} must never be indexed"


def test_the_twenty_async_indexes_match_the_design() -> None:
    """design › Data model: the twenty async indexes (one file each) —
    the fifteen delivered plus the two add-entity-audit-trail indexes plus
    add-four-date-model's three (0042–0044)."""
    indexed: set[tuple[str, str]] = set()
    for stmt in _statements():
        lowered = stmt.lower()
        if lowered.startswith(("create index async", "create unique index async")):
            match = re.search(r"ON (\w+) \(([^)]+)\)", stmt, re.IGNORECASE)
            assert match, stmt
            indexed.add((match.group(1), match.group(2).replace(" ", "")))
    assert indexed == {
        ("orchestration_plan", "product_order_id"),
        ("orchestration_plan", "state"),
        ("orchestration_plan_item", "plan_id"),
        ("orchestration_plan_item", "service_order_id"),
        ("orchestration_plan_item", "plan_id,state"),
        ("orchestration_plan_item", "due_date"),
        ("orchestration_plan_item", "service_order_item_id"),
        ("orchestration_fallout_task", "item_id"),
        ("orchestration_fallout_task", "state"),
        ("orchestration_fallout_task", "product_order_id"),
        ("orchestration_plan_revision", "plan_id,generation"),
        ("orchestration_order_status", "service_order_id"),
        ("orchestration_order_status", "state"),
        # add-entity-audit-trail (design › Data model / Q7).
        ("orchestration_audit_record", "entity_type,entity_id,recorded_at"),
        ("orchestration_audit_record", "order_id,recorded_at"),
        # add-four-date-model (0042–0044).
        ("orchestration_plan_item", "sla_basis_date"),
        ("orchestration_plan_item", "derived_status"),
        ("orchestration_plan_item", "product_order_item_id"),
    } | {
        # The two unique indexes carry their own ON clauses.
        ("orchestration_fallout_task", "item_id"),
        ("orchestration_plan_revision", "plan_id,revision_ref"),
    }


def test_dsql_unsupported_syntax_absent() -> None:
    all_sql = " ".join(_statements()).lower()
    assert "create type" not in all_sql  # enums are text + CHECK
    assert "truncate" not in all_sql
    assert "temporary" not in all_sql
    assert "create extension" not in all_sql


def test_uuid_primary_keys_use_gen_random_uuid() -> None:
    """Every table with a uuid PK uses ``gen_random_uuid()``; the
    ``orchestration_order_status`` roll-up is keyed by ``product_order_id``
    (text PK, design › Data model)."""
    for stmt in _statements():
        if not stmt.lower().startswith("create table "):
            continue
        if "orchestration_order_status" in stmt.split("(", 1)[0]:
            assert (
                " ".join(stmt.lower().split()).count(
                    "product_order_id text primary key"
                )
                == 1
            )
            continue
        assert "uuid primary key default gen_random_uuid()" in stmt.lower(), stmt


# --------------------------------------------------------------------------
# 2. The 12-month structural assertion (no TTL/expiry anywhere)
# --------------------------------------------------------------------------


def test_no_ttl_or_expiry_column_in_any_migration() -> None:
    """The 12-month rule is structural: no migration declares a TTL, expiry,
    aging or closure column anywhere — an order open over a year keeps
    progressing (design › Data model / D3)."""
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
            "12-month rule is structural; no migration may age rows out"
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
        if sql.strip().lower().startswith(("create ", "insert into orchestration"))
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


# ---------------------------------------------------------------------------
# add-four-date-model (task 3.1): the four-date column sets on
# orchestration_plan and orchestration_plan_item, the NOT VALID CHECK enums
# validated asynchronously, and the three date / derived-status /
# product-order-item indexes (migrations 0034–0044, allocated range
# 0034–0054, next free 0055).
# ---------------------------------------------------------------------------

FOUR_DATE_MIGRATIONS = [
    "0034_alter_orchestration_plan_four_dates.sql",
    "0035_alter_orchestration_plan_item_four_dates.sql",
    "0036_ck_orchestration_plan_item_sla_basis_source.sql",
    "0037_validate_ck_orchestration_plan_item_sla_basis_source.sql",
    "0038_ck_orchestration_plan_item_derived_status.sql",
    "0039_validate_ck_orchestration_plan_item_derived_status.sql",
    "0040_ck_orchestration_plan_lead_time_days.sql",
    "0041_validate_ck_orchestration_plan_lead_time_days.sql",
    "0042_idx_orchestration_plan_item_sla_basis_date.sql",
    "0043_idx_orchestration_plan_item_derived_status.sql",
    "0044_idx_orchestration_plan_item_product_order_item.sql",
]

#: The fifteen columns added to ``orchestration_plan_item`` (0035): the
#: product-order-item mapping, the four dates, SLA basis + source, at-risk /
#: overdue flags, derived status, the four jeopardy source flags and the
#: jeopardy reason. All nullable with no NOT NULL or DEFAULT (DSQL).
ITEM_FOUR_DATE_COLUMNS = (
    "add column product_order_item_id text",
    "add column requested_date timestamptz",
    "add column committed_date timestamptz",
    "add column forecast_date timestamptz",
    "add column actual_date timestamptz",
    "add column sla_basis_date timestamptz",
    "add column sla_basis_source text",
    "add column at_risk boolean",
    "add column overdue boolean",
    "add column derived_status text",
    "add column step_timer_jeopardy boolean",
    "add column slippage_jeopardy boolean",
    "add column hold_jeopardy boolean",
    "add column fallout_jeopardy boolean",
    "add column jeopardy_reason text",
)

#: The five-value orchestration derived-status vocabulary (ADR-0040 / 0042).
ORCH_DERIVED_STATUS_VALUES = "('complete','notapplicable','overdue','atrisk','ontrack')"


def _flattened_migration(name: str) -> str:
    path = MIGRATIONS_DIR / name
    if not path.exists():
        return ""
    body = _strip_comments(path.read_text(encoding="utf-8"))
    return " ".join(body.lower().split()).removesuffix(";")


def test_four_date_migrations_apply_in_order_within_the_allocated_range() -> None:
    """Task 3.1 verify: the eleven files apply through the delivered runner in
    version order, numbered inside the allocated range 0034–0054 (next free
    0055), one DDL per file, no CREATE TYPE, no jsonb index and no TTL."""
    files = sorted(
        p.name for p in MIGRATIONS_DIR.glob("*.sql") if 25 <= int(p.name[:4]) <= 54
    )
    assert files == FOUR_DATE_MIGRATIONS
    assert len(files) == 11
    for name in FOUR_DATE_MIGRATIONS:
        number = int(name[:4])
        assert 25 <= number <= 54, f"{name} outside the 0034–0054 allocation"
        stmt = _flattened_migration(name)
        assert "create type" not in stmt
        if stmt.startswith(("create index async", "create unique index async")):
            assert "jsonb" not in stmt, f"{name}: jsonb must not be indexed"
        assert "ttl" not in stmt, f"{name}: no TTL column may be added"


def test_orchestration_plan_snapshot_columns_are_added_nullable() -> None:
    """0034 / design › orchestration DDL: the plan snapshot columns —
    acceptance date, lead-time snapshot and opaque product dependencies —
    added nullable with no NOT NULL or DEFAULT (DSQL rejects both on ADD
    COLUMN)."""
    flat = _flattened_migration("0034_alter_orchestration_plan_four_dates.sql")
    assert flat.startswith("alter table orchestration_plan")
    for column in (
        "add column acceptance_date timestamptz",
        "add column lead_time_days integer",
        "add column product_dependencies jsonb",
    ):
        assert column in flat, f"missing {column}"
    assert "not null" not in flat
    assert "default" not in flat


def test_orchestration_plan_item_four_date_columns_are_added_nullable() -> None:
    """0035 / design › orchestration DDL: the item's four dates, SLA basis +
    source, at-risk/overdue flags, derived status, the four jeopardy source
    flags, ``jeopardy_reason`` and ``product_order_item_id`` — added
    nullable with no NOT NULL or DEFAULT (DSQL)."""
    flat = _flattened_migration("0035_alter_orchestration_plan_item_four_dates.sql")
    assert flat.startswith("alter table orchestration_plan_item")
    for column in ITEM_FOUR_DATE_COLUMNS:
        assert column in flat, f"missing {column}"
    assert "not null" not in flat
    assert "default" not in flat


def test_orchestration_sla_basis_source_check_is_not_valid_then_validated() -> None:
    """0036–0037: the two-value SLA-source CHECK
    ``('committed','leadTimeFallback')`` is added NOT VALID and validated
    asynchronously (NULL legacy rows pass the CHECK)."""
    add = _flattened_migration("0036_ck_orchestration_plan_item_sla_basis_source.sql")
    assert (
        "alter table orchestration_plan_item add constraint "
        "ck_orchestration_plan_item_sla_basis_source" in add
    )
    assert "check (sla_basis_source in ('committed','leadtimefallback'))" in add
    assert "not valid" in add
    validate = _flattened_migration(
        "0037_validate_ck_orchestration_plan_item_sla_basis_source.sql"
    )
    assert validate == (
        "alter table async orchestration_plan_item validate constraint "
        "ck_orchestration_plan_item_sla_basis_source"
    )


def test_orchestration_derived_status_check_uses_the_five_value_vocabulary() -> None:
    """0038–0039: the five-value derived-status CHECK
    (``complete, notApplicable, overdue, atRisk, onTrack``) is added NOT
    VALID and validated asynchronously (NULL legacy rows pass the CHECK)."""
    add = _flattened_migration("0038_ck_orchestration_plan_item_derived_status.sql")
    assert (
        "alter table orchestration_plan_item add constraint "
        "ck_orchestration_plan_item_derived_status" in add
    )
    assert f"check (derived_status in {ORCH_DERIVED_STATUS_VALUES})" in add
    assert "not valid" in add
    validate = _flattened_migration(
        "0039_validate_ck_orchestration_plan_item_derived_status.sql"
    )
    assert validate == (
        "alter table async orchestration_plan_item validate constraint "
        "ck_orchestration_plan_item_derived_status"
    )


def test_orchestration_lead_time_days_check_is_bounded_and_nullable() -> None:
    """0040–0041: the lead-time bounds CHECK (1..365, NULL allowed for legacy
    rows) is added NOT VALID and validated asynchronously."""
    add = _flattened_migration("0040_ck_orchestration_plan_lead_time_days.sql")
    assert (
        "alter table orchestration_plan add constraint "
        "ck_orchestration_plan_lead_time_days" in add
    )
    assert (
        "check (lead_time_days is null or "
        "(lead_time_days >= 1 and lead_time_days <= 365))" in add
    )
    assert "not valid" in add
    validate = _flattened_migration(
        "0041_validate_ck_orchestration_plan_lead_time_days.sql"
    )
    assert validate == (
        "alter table async orchestration_plan validate constraint "
        "ck_orchestration_plan_lead_time_days"
    )


def test_four_date_indexes_are_async_and_cover_basis_status_and_order_item() -> None:
    """0042–0044: the SLA-basis-date, derived-status and product-order-item
    indexes, each ``CREATE INDEX ASYNC`` on a typed column (never jsonb)."""
    assert _flattened_migration(
        "0042_idx_orchestration_plan_item_sla_basis_date.sql"
    ) == (
        "create index async orchestration_plan_item_sla_basis_date_idx "
        "on orchestration_plan_item (sla_basis_date)"
    )
    assert _flattened_migration(
        "0043_idx_orchestration_plan_item_derived_status.sql"
    ) == (
        "create index async orchestration_plan_item_derived_status_idx "
        "on orchestration_plan_item (derived_status)"
    )
    assert _flattened_migration(
        "0044_idx_orchestration_plan_item_product_order_item.sql"
    ) == (
        "create index async orchestration_plan_item_product_order_item_idx "
        "on orchestration_plan_item (product_order_item_id)"
    )
