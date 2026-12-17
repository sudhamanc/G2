"""Migration tests for the project-management tables (tasks 2.1/2.2).

Layers, per the tasks' verify criteria:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (``text`` + ``CHECK`` enums, no ``CREATE TYPE``, ``CREATE INDEX
   ASYNC``, jsonb never filtered on, no interpolation);
2. **Schema assertions** — the partial unique index (D2), the CHECK
   constraints and the typed filter columns exist (design §2);
3. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing;
4. **The ``project_outbox`` parity** — the ``outbox/`` files are derived
   from py-common's ``OUTBOX_DDL`` (table renamed per m-0027/D9), statement
   for statement (the ``party_account_outbox`` / ``product_ordering_outbox``
   precedent), and the parity test fails when a statement is altered.
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"

#: The ``project_``-prefixed tables the design's data model defines
#: (#6 design §2 + add-project-reporting-and-appointments: ``project_appointment``
#: and ``project_status_report`` + add-appointment-flowback:
#: ``project_flowback_rejection``); ``project_outbox`` lives in ``outbox/``.
EXPECTED_TABLES = {
    "project_customer_project",
    "project_site",
    "project_order",
    "project_order_site",
    "project_order_item",
    "project_milestone",
    "project_ra_item",
    "project_task",
    "project_appointment",
    "project_status_report",
    "project_flowback_rejection",
    # add-entity-audit-trail (ADR-0021; migration range 0090–0114, m-1647).
    "project_audit_record",
}

#: The async index statements in ``migrations/`` (design §2: the partial
#: unique index + the filter/sort indexes — #6's twelve plus the reporting
#: change's four appointment + two report indexes plus
#: add-appointment-flowback's three: the source-ref backstop, the rejection
#: event_id unique key and the created_at browse index, plus
#: add-entity-audit-trail's entity+time index).
EXPECTED_ASYNC_INDEXES = 22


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


def _table_statement(table: str) -> str:
    return next(
        s for s in _statements() if s.lower().startswith(f"create table {table} ")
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


def test_no_create_type_and_no_truncate() -> None:
    """DSQL has no CREATE TYPE and no TRUNCATE (AGENTS.md §8.4)."""
    for stmt in _statements():
        lowered = stmt.lower()
        assert not lowered.startswith("create type"), "CREATE TYPE is unsupported"
        assert not lowered.startswith("truncate"), "TRUNCATE is unsupported"


def test_no_cascade_foreign_keys() -> None:
    """Plain REFERENCES without ON DELETE CASCADE (design §2)."""
    for stmt in _statements():
        assert "cascade" not in stmt.lower(), f"unexpected CASCADE in {stmt[:60]!r}"


# --------------------------------------------------------------------------
# 2. Schema assertions (the design §2 guarantees)
# --------------------------------------------------------------------------


def test_all_design_tables_are_created() -> None:
    created: set[str] = set()
    for stmt in _statements():
        if stmt.lower().startswith("create table "):
            name = stmt.split("(", 1)[0].split()[2].strip()
            created.add(name)
    assert created == EXPECTED_TABLES


def test_partial_unique_index_enforces_one_active_orderfeed_project_per_customer() -> (
    None
):
    """D2: the partial unique index ``WHERE source='orderFeed' AND
    state='active'`` exists (DSQL ≥ 2026-10)."""
    indexes = [
        s
        for s in _statements()
        if s.lower().startswith("create unique index async")
        and "uq_project_customer_project_orderfeed" in s.lower()
    ]
    assert len(indexes) == 1
    stmt = " ".join(indexes[0].lower().split())
    assert "uq_project_customer_project_orderfeed" in stmt
    assert "on project_customer_project (customer_external_id)" in stmt
    assert "where source = 'orderfeed' and state = 'active'" in stmt


def test_state_machine_and_enum_check_constraints_exist() -> None:
    project = _table_statement("project_customer_project")
    assert "CHECK (state IN ('active', 'closed'))" in project
    assert "CHECK (source IN ('orderFeed', 'manual'))" in project

    milestone = _table_statement("project_milestone")
    assert "CHECK (state IN ('pending', 'achieved'))" in milestone

    ra_item = _table_statement("project_ra_item")
    assert "CHECK (ra_type IN ('risk', 'assumption', 'issue', 'dependency'))" in ra_item
    assert "CHECK (status IN ('open', 'inProgress', 'closed'))" in ra_item

    task = _table_statement("project_task")
    assert "CHECK (status IN ('open', 'inProgress', 'completed'))" in task


def test_dedup_and_natural_key_unique_constraints_exist() -> None:
    """D6 (site dedup key) + the order/order-item/milestone natural keys."""
    site = _table_statement("project_site")
    assert "UNIQUE (customer_project_id, site_code)" in site
    order = _table_statement("project_order")
    assert "UNIQUE (order_id)" in order
    item = _table_statement("project_order_item")
    assert "UNIQUE (order_project_id, order_item_id)" in item
    milestone = _table_statement("project_milestone")
    assert "UNIQUE (order_project_id)" in milestone


def test_typed_filter_columns_exist() -> None:
    """Every filtered/sorted field is a typed column (DSQL rule 5); jsonb
    columns are only the opaque payloads (place_ref, transitions, outbox
    payload) and are never indexed."""
    project = _table_statement("project_customer_project")
    assert "customer_external_id text NOT NULL" in project
    assert "state                text NOT NULL" in project
    assert "source               text NOT NULL" in project

    order = _table_statement("project_order")
    assert "order_state               text NOT NULL" in order
    assert "requested_completion_date timestamptz" in order

    item = _table_statement("project_order_item")
    assert "state            text NOT NULL" in item
    assert "jeopardy         boolean NOT NULL DEFAULT false" in item

    milestone = _table_statement("project_milestone")
    assert "due_date            timestamptz NOT NULL" in milestone
    assert "state               text NOT NULL DEFAULT 'pending'" in milestone
    assert "jeopardy            boolean NOT NULL DEFAULT false" in milestone

    ra_item = _table_statement("project_ra_item")
    assert "status              text NOT NULL DEFAULT 'open'" in ra_item
    assert "transitions         jsonb NOT NULL DEFAULT '[]'::jsonb" in ra_item

    task = _table_statement("project_task")
    assert "status              text NOT NULL DEFAULT 'open'" in task
    assert "transitions         jsonb NOT NULL DEFAULT '[]'::jsonb" in task


def test_appointment_schema_guarantees_exist() -> None:
    """design §2 (D1/D3): typed FK + filter/sort columns, the TMF646 status
    CHECK enum, the window CHECK, the append-only transitions jsonb and
    ``created_by`` (never from client input, R3)."""
    appointment = _table_statement("project_appointment")
    flat = " ".join(appointment.split())
    assert (
        "customer_project_id uuid NOT NULL REFERENCES project_customer_project(id)"
        in flat
    )
    assert "site_id uuid REFERENCES project_site(id)" in flat
    assert "status text NOT NULL DEFAULT 'initialized'" in flat
    assert "valid_for_start timestamptz NOT NULL" in flat
    assert "valid_for_end timestamptz NOT NULL" in flat
    assert (
        "CHECK (status IN ('initialized', 'confirmed', 'cancelled', 'completed', 'failed'))"
        in flat
    )
    assert "CHECK (valid_for_end > valid_for_start)" in flat
    for column in (
        "related_party jsonb NOT NULL DEFAULT '[]'::jsonb",
        "related_place jsonb NOT NULL DEFAULT '{}'::jsonb",
        "related_entity jsonb NOT NULL DEFAULT '[]'::jsonb",
        "transitions jsonb NOT NULL DEFAULT '[]'::jsonb",
    ):
        assert column in flat, f"missing jsonb column {column!r}"
    for column in ("confirmed_at", "completed_at", "failed_at", "cancelled_at"):
        assert f"{column} timestamptz" in flat, f"missing transition timestamp {column}"
    assert "created_by text NOT NULL" in flat


def test_status_report_schema_guarantees_exist() -> None:
    """design §2 (D5): insert-only instance — typed ``generated_at`` (the
    newest-first sort key), the opaque ``snapshot`` jsonb, the ``export_key``
    text set on first export and ``created_by``."""
    report = _table_statement("project_status_report")
    flat = " ".join(report.split())
    assert (
        "customer_project_id uuid NOT NULL REFERENCES project_customer_project(id)"
        in flat
    )
    assert "generated_at timestamptz NOT NULL DEFAULT now()" in flat
    assert "snapshot jsonb NOT NULL" in flat
    assert "export_key text" in flat
    assert "created_by text NOT NULL" in flat


def test_project_audit_record_schema_guarantees_exist() -> None:
    """add-entity-audit-trail (design › Data model / D1 / ADR-0021): the
    ``project_audit_record`` table — typed columns for every filtered or sorted
    field, the three text + CHECK enums (the PM vocabularies), the
    never-queried jsonb value maps, the ``recorded_at`` sort key, the
    always-NULL ``order_id`` column (PM entities are not order-keyed) and
    **no foreign keys** (the trail must stay independently appendable)."""
    audit = _table_statement("project_audit_record")
    flat = " ".join(audit.lower().split())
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
        assert column in flat, f"column {column!r} missing from project_audit_record"
    # The three CHECK enums (the PM vocabularies).
    assert "check (entity_type in ('projectsite','projecttask','raitem'))" in flat
    assert "check (action in ('create','update','statechange'))" in flat
    assert "check (actor_type in ('human','system','agent'))" in flat
    # No foreign keys (design › Data model).
    assert "references" not in flat, "the audit table must have no foreign keys"
    assert "foreign key" not in flat


def test_jsonb_columns_are_never_indexed() -> None:
    """DSQL rule 5: jsonb columns are not indexable (design §2, D9)."""
    for stmt in _statements():
        if stmt.lower().startswith("create index async") or stmt.lower().startswith(
            "create unique index async"
        ):
            lowered = stmt.lower()
            assert "jsonb" not in lowered
            assert "transitions" not in lowered
            assert "place_ref" not in lowered
            assert "related_party" not in lowered
            assert "related_place" not in lowered
            assert "related_entity" not in lowered
            assert "snapshot" not in lowered
            # add-entity-audit-trail: the never-queried value maps.
            assert "old_values" not in lowered
            assert "new_values" not in lowered
            assert "context" not in lowered


def test_the_twenty_two_async_indexes_exist() -> None:
    indexes = [
        s
        for s in _statements()
        if s.lower().startswith(("create index async", "create unique index async"))
    ]
    assert len(indexes) == EXPECTED_ASYNC_INDEXES
    indexed = " ".join(" ".join(indexes).lower().split())
    for column in (
        "project_customer_project (customer_external_id)",
        "project_site (customer_project_id)",
        "project_order (customer_project_id)",
        "project_order_site (site_id)",
        "project_order_item (order_project_id)",
        "project_milestone (customer_project_id)",
        "project_milestone (due_date)",
        "project_ra_item (customer_project_id)",
        "project_ra_item (status)",
        "project_task (customer_project_id)",
        "project_task (status)",
        # add-project-reporting-and-appointments (design §2):
        "project_appointment (customer_project_id)",
        "project_appointment (site_id)",
        "project_appointment (status)",
        "project_appointment (valid_for_start)",
        "project_status_report (customer_project_id)",
        "project_status_report (customer_project_id, generated_at)",
        # add-appointment-flowback (design › Data model › 2):
        "project_appointment (source_system_id, source_external_ref)",
        "project_flowback_rejection (event_id)",
        "project_flowback_rejection (created_at)",
        # add-entity-audit-trail (design › Data model / Q7):
        "project_audit_record (entity_type, entity_id, recorded_at)",
    ):
        assert column in indexed, f"missing async index on {column}"


def test_no_index_declares_a_sort_order() -> None:
    """DSQL rejects sort order on index keys (m-0756 platform constraint —
    the integration-hub deploy blocker). The newest-first report list is
    served by a backward scan of the ascending B-tree."""
    for stmt in _statements():
        if stmt.lower().startswith(("create index async", "create unique index async")):
            lowered = stmt.lower()
            assert " desc" not in lowered, f"sort order on an index key: {stmt[:80]!r}"
            assert " asc" not in lowered, f"sort order on an index key: {stmt[:80]!r}"


# --------------------------------------------------------------------------
# 3. Idempotent application through the migration runner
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
# 4. project_outbox parity with py-common's OUTBOX_DDL (task 2.2)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement with
    the table renamed ``outbox`` → ``project_outbox`` — statement for
    statement, so the custom resource's bundled copy stays faithful to
    py-common's contract (the ``party_account_outbox`` precedent)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL, strict=True):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "project_outbox")
        assert body == expected, f"{path.name} drifted from OUTBOX_DDL"


def test_outbox_parity_test_fails_when_a_statement_is_altered() -> None:
    """The parity test is a real guard: altering one derived statement makes
    the comparison fail (task 2.2 verify)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    ddl = OUTBOX_DDL[0]
    altered = ddl.replace(
        "published_at timestamptz", "published_at timestamptz NOT NULL"
    )
    expected = altered.replace("outbox", "project_outbox")
    body = _strip_comments(files[0].read_text(encoding="utf-8"))
    assert body != expected, "the parity comparison must detect an altered statement"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"


# ---------------------------------------------------------------------------
# add-appointment-flowback (task 3.1): the source-attribution columns, the
# source CHECK widening and the project_flowback_rejection audit table.
# ---------------------------------------------------------------------------


def test_flowback_migrations_apply_in_order() -> None:
    """Task 3.1 verify: the seven files apply through the delivered runner in
    version order (the allocated range 0115–0121; the next free number is
    verified at merge — any drift renumbers the block, a board item)."""
    files = sorted(p.name for p in MIGRATIONS_DIR.glob("01*.sql"))
    assert files == [
        "0115_project_appointment_source_columns.sql",
        "0116_add_project_appointment_source_check.sql",
        "0117_validate_project_appointment_source_check.sql",
        "0118_idx_project_appointment_source_ref_uq.sql",
        "0119_project_flowback_rejection.sql",
        "0120_idx_project_flowback_rejection_event_uq.sql",
        "0121_idx_project_flowback_rejection_created.sql",
    ]


def test_appointment_source_columns_exist() -> None:
    """Task 3.1: the additive typed columns with the DEFAULT 'native'
    backfill (no data migration)."""
    alters = [
        s
        for s in _statements()
        if s.lower().startswith("alter table project_appointment")
        and "add column" in s.lower()
    ]
    assert len(alters) == 1
    flat = " ".join(alters[0].lower().split())
    assert "add column source text not null default 'native'" in flat
    assert "add column source_system_id text" in flat
    assert "add column source_external_ref text" in flat


def test_source_check_follows_the_not_valid_pattern() -> None:
    """Task 3.1: the source CHECK is added NOT VALID then validated
    asynchronously (the delivered 0013–0015 precedent)."""
    alters = [
        " ".join(s.lower().split())
        for s in _statements()
        if s.lower().startswith("alter table")
        and "project_appointment" in s.lower()
        and ("add constraint" in s.lower() or "validate constraint" in s.lower())
    ]
    assert any(
        "add constraint ck_project_appointment_source" in s
        and "check (source in ('native','external'))" in s
        and "not valid" in s
        for s in alters
    ), alters
    assert any(
        "alter table async project_appointment validate constraint "
        "ck_project_appointment_source" in s
        for s in alters
    ), alters


def test_flowback_rejection_schema_guarantees_exist() -> None:
    """Task 3.1 / D10: the rejection audit table — typed columns, the non-empty
    reason code + message, the nullable customer_project_id (an unresolvable
    project has none) and the event_id dedupe layer."""
    rejection = _table_statement("project_flowback_rejection")
    flat = " ".join(rejection.lower().split())
    assert "source_system_id text not null" in flat
    assert "source_external_ref text" in flat
    assert "customer_project_id uuid" in flat
    assert "event_id uuid not null" in flat
    assert "reason_code text not null" in flat
    assert "reason_message text not null" in flat
    assert "correlation_id text not null" in flat
    assert "error_code text not null default '400'" in flat
    assert "created_at timestamptz not null default now()" in flat
