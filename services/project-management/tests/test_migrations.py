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
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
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
    # add-pm-assignment-and-checklists (design › Data model › M04–M11;
    # migration range 0029–0059, m-1647).
    "project_assignment_history",
    "project_assignment_rule",
    "project_task_action",
    "project_checklist_template",
    "project_checklist_template_item",
    "project_checklist",
    "project_checklist_item",
    "project_customer_acceptance",
    # add-project-documents-and-notes (design › Data model; migration range
    # 0060–0089, m-1647): the document header + immutable versions, the
    # required-document configuration and the generic notes.
    "project_document",
    "project_document_version",
    "project_document_requirement",
    "project_note",
    # add-project-hierarchy-model (amended design › Data model, blocker D1;
    # migration range 0145–0159): the rollout group, release and release-site
    # tables.
    "project_rollout_group",
    "project_release",
    "project_release_site",
}

#: The async index statements in ``migrations/`` (design §2: the partial
#: unique index + the filter/sort indexes — #6's twelve plus the reporting
#: change's four appointment + two report indexes plus
#: add-appointment-flowback's three: the source-ref backstop, the rejection
#: event_id unique key and the created_at browse index, plus
#: add-entity-audit-trail's entity+time index, plus
#: add-pm-assignment-and-checklists' ten (M12–M21): the partial unassigned-
#: queue index, the overdue (status, due_date) and follow-ups (owner, status)
#: task indexes, the history/rule/action indexes, the one-checklist-per-
#: project-per-kind unique index, the two checklist-item indexes and the
#: unique acceptance-per-project index, plus add-project-documents-and-notes'
#: ten (0061–0073): the document identity unique index + the project/site/
#: order/type indexes, the version browse index, the requirement spec-ref index
#: and the note project-created/site/order indexes, plus add-four-date-model's
#: four (0141–0144): the three derived-status indexes and the order
#: expected-completion index, and add-project-hierarchy-model's five
#: (0155–0159): the rollout-group project index, the two release indexes
#: (group, project), the site release-state index and the site rollout-group
#: index, plus assign-projects-through-user-groups' two (0163–0164): the
#: partial group-queue index and the partial unassigned-queue v2 index (0165
#: drops the superseded delivered index, it is not a new CREATE INDEX ASYNC).
EXPECTED_ASYNC_INDEXES = 53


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


def test_the_async_indexes_exist() -> None:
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
        # add-pm-assignment-and-checklists (design › Data model › M12–M21):
        "project_customer_project (created_at) where owner_user_id is null",
        "project_task (status, due_date)",
        "project_task (owner, status)",
        "project_assignment_history (customer_project_id)",
        "project_assignment_rule (active, priority)",
        "project_checklist (customer_project_id, kind)",
        "project_checklist_item (project_checklist_id)",
        "project_checklist_item (assigned_to_user_id, state)",
        "project_task_action (project_task_id)",
        "project_customer_acceptance (customer_project_id)",
        # add-project-documents-and-notes (design › Data model, 0061–0073):
        "project_document (name_key, document_type, customer_project_id, scope_key)",
        "project_document (customer_project_id)",
        "project_document (site_id)",
        "project_document (order_id)",
        "project_document (document_type)",
        "project_document_version (document_id, version)",
        "project_document_requirement (product_specification_ref)",
        "project_note (customer_project_id, created_at)",
        "project_note (site_id)",
        "project_note (order_id)",
        # add-four-date-model (0141–0144):
        "project_milestone (derived_status)",
        "project_order_item (derived_status)",
        "project_site (derived_status)",
        "project_order (expected_completion_date)",
        # assign-projects-through-user-groups (0163–0164):
        (
            "project_customer_project (owner_group_id, created_at) "
            "where owner_group_id is not null"
        ),
        (
            "project_customer_project (created_at) "
            "where owner_user_id is null and owner_group_id is null"
        ),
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
    """Task 3.1 verify: the eight files apply through the delivered runner in
    version order (the allocated range 0115–0122; 0122 is the m-2589 DSQL-
    compatible backfill — any drift renumbers the block, a board item)."""
    files = sorted(
        p.name for p in MIGRATIONS_DIR.glob("*.sql") if 115 <= int(p.name[:4]) <= 122
    )
    assert files == [
        "0115_project_appointment_source_columns.sql",
        "0116_add_project_appointment_source_check.sql",
        "0117_validate_project_appointment_source_check.sql",
        "0118_idx_project_appointment_source_ref_uq.sql",
        "0119_project_flowback_rejection.sql",
        "0120_idx_project_flowback_rejection_event_uq.sql",
        "0121_idx_project_flowback_rejection_created.sql",
        "0122_backfill_project_appointment_source.sql",
    ]


def test_appointment_source_columns_exist() -> None:
    """Task 3.1 / m-2589: the additive typed columns — ``source`` is added
    **nullable** (DSQL does not support NOT NULL/DEFAULT on ADD COLUMN,
    FeatureNotSupported — the b6fba9f2 catalog precedent) and the idempotent
    backfill 0122 sets existing rows to 'native' (no data migration beyond
    that)."""
    alters = [
        s
        for s in _statements()
        if s.lower().startswith("alter table project_appointment")
        and "add column" in s.lower()
    ]
    assert len(alters) == 1
    flat = " ".join(alters[0].lower().split())
    assert "add column source text" in flat
    assert "not null" not in flat, "ADD COLUMN must not carry NOT NULL (DSQL)"
    assert "default" not in flat, "ADD COLUMN must not carry DEFAULT (DSQL)"
    assert "add column source_system_id text" in flat
    assert "add column source_external_ref text" in flat


def test_appointment_source_backfill_is_idempotent_dml() -> None:
    """m-2589: the DSQL-compatible form — 0122 backfills 'native' with an
    idempotent ``UPDATE … WHERE source IS NULL`` (a no-op on re-run and once
    every row carries a value; DML-only file, DSQL rule 9)."""
    body = _strip_comments(
        (MIGRATIONS_DIR / "0122_backfill_project_appointment_source.sql").read_text(
            encoding="utf-8"
        )
    )
    flat = " ".join(body.lower().split())
    assert flat.startswith("update project_appointment")
    assert "set source = 'native'" in flat
    assert "where source is null" in flat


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


# ---------------------------------------------------------------------------
# add-pm-assignment-and-checklists (tasks 2.1–2.3): the ownership/readiness
# ALTERs, the eight new tables and the unique invariants.
# ---------------------------------------------------------------------------


def _alter_statements(table: str) -> list[str]:
    return [s for s in _statements() if s.lower().startswith(f"alter table {table}")]


def test_owner_and_readiness_alter_is_one_statement_two_actions() -> None:
    """Task 2.1 / M01 / m-2589: one ALTER adds both columns — ``owner_user_id``
    (nullable, the OCC-conditional claim key) and ``execution_readiness``
    (added **nullable** — DSQL does not support NOT NULL/DEFAULT on ADD COLUMN,
    FeatureNotSupported, the b6fba9f2 catalog precedent — with the idempotent
    backfill 0051); the delivered state enum is untouched (D6)."""
    alters = _alter_statements("project_customer_project")
    m01 = [s for s in alters if "add column owner_user_id" in s.lower()]
    assert len(m01) == 1, "M01 must add owner_user_id exactly once"
    flat = " ".join(m01[0].lower().split())
    assert "add column owner_user_id text" in flat
    assert "add column execution_readiness text" in flat
    assert "not null" not in flat, "ADD COLUMN must not carry NOT NULL (DSQL)"
    assert "default" not in flat, "ADD COLUMN must not carry DEFAULT (DSQL)"
    # The delivered state CHECK is not modified by this change (additive-only).
    assert "ck_project_customer_project_state" not in flat


def test_readiness_backfill_is_idempotent_dml() -> None:
    """m-2589: the DSQL-compatible form — 0051 backfills 'pending' with an
    idempotent ``UPDATE … WHERE execution_readiness IS NULL`` (a no-op on
    re-run; DML-only file, DSQL rule 9; the number sits inside the allocated
    0029–0059 range)."""
    body = _strip_comments(
        (MIGRATIONS_DIR / "0051_backfill_project_execution_readiness.sql").read_text(
            encoding="utf-8"
        )
    )
    flat = " ".join(body.lower().split())
    assert flat.startswith("update project_customer_project")
    assert "set execution_readiness = 'pending'" in flat
    assert "where execution_readiness is null" in flat


def test_task_status_check_drop_then_readd_with_bypassed() -> None:
    """Task 2.1 / M02+M03: the delivered status CHECK is dropped (M02) then
    re-added extended with 'bypassed' (M03), and ``owner`` is relaxed to
    nullable — one ALTER, two actions, NOT VALID (the enum is a superset).
    ``ALTER COLUMN … DROP NOT NULL`` is DSQL-supported syntax (DSQL user guide
    › ALTER TABLE — verified for the m-2589 deploy blocker)."""
    # M02 — the drop.
    drops = [
        s
        for s in _statements()
        if s.lower().startswith("alter table project_task drop constraint")
    ]
    assert len(drops) == 1
    assert "ck_project_task_status" in drops[0].lower()
    # M03 — the re-add (owner nullable + extended CHECK).
    readds = [
        s
        for s in _alter_statements("project_task")
        if "add constraint ck_project_task_status" in s.lower()
    ]
    assert len(readds) == 1
    flat = " ".join(readds[0].lower().split())
    assert "alter column owner drop not null" in flat
    assert "check (status in ('open', 'inprogress', 'completed', 'bypassed'))" in flat
    assert "not valid" in flat


def test_readiness_convention_check_is_optional_and_not_valid() -> None:
    """Task 2.3 / M22 (optional, allocation allows): the readiness convention
    CHECK is added NOT VALID (the column was added nullable in 0029 — DSQL has
    no DEFAULT on ADD COLUMN — and the idempotent backfill 0051 sets existing
    rows to 'pending'; NULL rows pass the CHECK until it lands)."""
    alters = _alter_statements("project_customer_project")
    readiness = [
        s for s in alters if "ck_project_customer_project_readiness" in s.lower()
    ]
    assert len(readiness) == 1
    flat = " ".join(readiness[0].lower().split())
    assert "check (execution_readiness in ('pending', 'ready'))" in flat
    assert "not valid" in flat


def test_no_add_column_carries_not_null_or_default() -> None:
    """m-2589 (DSQL FeatureNotSupported — the deploy blocker): Aurora DSQL
    rejects ``ALTER TABLE ADD COLUMN`` with a NOT NULL or DEFAULT clause
    (``ADD COLUMN with constraint not supported``). Defaults land via an
    idempotent DML backfill and NOT NULL via ``ADD CONSTRAINT … NOT VALID
    CHECK`` (the b6fba9f2 catalog precedent). CREATE TABLE column defaults are
    fine — only the ALTER TABLE ADD COLUMN form is rejected."""
    for stmt in _statements():
        lowered = stmt.lower()
        if not lowered.startswith("alter table"):
            continue
        for clause in re.findall(r"add\s+column\b[^,;]*", lowered):
            assert "not null" not in clause, (
                f"ADD COLUMN with NOT NULL is rejected by DSQL: {clause.strip()!r}"
            )
            assert "default" not in clause, (
                f"ADD COLUMN with DEFAULT is rejected by DSQL: {clause.strip()!r}"
            )


def test_no_add_column_carries_an_inline_constraint() -> None:
    """Amended design › Data model (blocker D1): DSQL rejects ANY inline column
    constraint on ADD COLUMN (SQLSTATE 0A000 — ``ALTER TABLE ADD COLUMN with
    constraint not supported``). A new constrained column uses plain
    ``ADD COLUMN``, then ``ADD CONSTRAINT … NOT VALID``, then
    ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT`` (the 0116/0117 precedent)."""
    for stmt in _statements():
        lowered = stmt.lower()
        if not lowered.startswith("alter table"):
            continue
        for clause in re.findall(r"add\s+column\b[^,;]*", lowered):
            for keyword in (
                "constraint",
                "check",
                "references",
                "unique",
                "primary key",
            ):
                assert keyword not in clause, (
                    f"ADD COLUMN with inline {keyword!r} is rejected by DSQL "
                    f"(0A000): {clause.strip()!r}"
                )


def test_pm_workspace_new_table_schema_guarantees_exist() -> None:
    """Task 2.2 / M04–M11: the eight new tables — UUID PKs, text + CHECK
    enums (no CREATE TYPE), typed columns for every filter/sort field, no
    jsonb predicates."""
    # M04 — assignment history (append-only; mode enum; previous owner nullable).
    history = " ".join(_table_statement("project_assignment_history").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in history
    assert (
        "customer_project_id uuid not null references project_customer_project(id)"
        in history
    )
    assert "previous_owner_user_id text" in history  # nullable
    assert "owner_user_id text not null" in history
    assert (
        "mode text not null check (mode in ('claim', 'assign', 'transfer', 'rule'))"
        in history
    )
    assert "actor_user_id text not null" in history
    assert "acted_at timestamptz not null default now()" in history

    # M05 — assignment rule (unique priority; typed condition columns).
    rule = " ".join(_table_statement("project_assignment_rule").lower().split())
    assert "priority integer not null" in rule
    assert "customer_external_id text not null" in rule
    assert "target_user_id text not null" in rule
    assert "active boolean not null default true" in rule
    assert "constraint uq_project_assignment_rule_priority unique (priority)" in rule

    # M06 — task action (append-only; action enum; reason nullable).
    action = " ".join(_table_statement("project_task_action").lower().split())
    assert "project_task_id uuid not null references project_task(id)" in action
    assert (
        "action text not null check (action in ('recall', 'bypass', 'transfer'))"
        in action
    )
    assert "actor_user_id text not null" in action
    assert "reason text" in action  # nullable (mandatory for bypass is domain-checked)
    assert "previous_owner text" in action
    assert "new_owner text" in action

    # M07 — checklist template (kind enum; priority tie-break; active flag).
    template = " ".join(_table_statement("project_checklist_template").lower().split())
    assert "kind text not null check (kind in ('handoff', 'closure'))" in template
    assert "name text not null" in template
    assert "priority integer not null default 0" in template
    assert "active boolean not null default true" in template

    # M08 — template item (immutable after create; reserved item_key + seam).
    item = " ".join(_table_statement("project_checklist_template_item").lower().split())
    assert "template_id uuid not null references project_checklist_template(id)" in item
    assert "label text not null" in item
    assert "mandatory boolean not null default false" in item
    assert "item_key text" in item
    assert "default_owner_user_id text" in item
    assert "document_type_binding text" in item  # RESERVED seam (D13), never read here
    assert "position integer not null default 0" in item

    # M09 — checklist instance (one per project per kind; template ref nullable).
    checklist = " ".join(_table_statement("project_checklist").lower().split())
    assert (
        "customer_project_id uuid not null references project_customer_project(id)"
        in checklist
    )
    assert "kind text not null check (kind in ('handoff', 'closure'))" in checklist
    assert "template_id uuid references project_checklist_template(id)" in checklist

    # M10 — checklist item (state enum; copied fields; completion actor/time).
    citem = " ".join(_table_statement("project_checklist_item").lower().split())
    assert (
        "project_checklist_id uuid not null references project_checklist(id)" in citem
    )
    assert (
        "template_item_id uuid references project_checklist_template_item(id)" in citem
    )
    assert "item_key text" in citem
    assert "label text not null" in citem
    assert "mandatory boolean not null default false" in citem
    assert (
        "state text not null default 'open' check (state in ('open', 'complete'))"
        in citem
    )
    assert "assigned_to_user_id text" in citem
    assert "completed_by_user_id text" in citem
    assert "completed_at timestamptz" in citem

    # M11 — acceptance archive (no UPDATE/DELETE; evidence ref inert).
    acceptance = " ".join(
        _table_statement("project_customer_acceptance").lower().split()
    )
    assert (
        "customer_project_id uuid not null references project_customer_project(id)"
        in acceptance
    )
    assert "accepted_by_user_id text not null" in acceptance
    assert "accepted_at timestamptz not null default now()" in acceptance
    assert "evidence_reference text" in acceptance
    # No jsonb anywhere in the eight new tables (DSQL rule 5 — never a predicate).
    for table in (
        "project_assignment_history",
        "project_assignment_rule",
        "project_task_action",
        "project_checklist_template",
        "project_checklist_template_item",
        "project_checklist",
        "project_checklist_item",
        "project_customer_acceptance",
    ):
        assert "jsonb" not in _table_statement(table).lower(), table


def test_unique_invariants_are_declared_and_reject_duplicates() -> None:
    """Task 2.3 / M17 + M21: the two unique invariants are declared on the
    right columns AND reject a duplicate insert (the invariant the domain code
    relies on: 23505 → re-read the committed instance / 409 ImmutableRecord).

    The behavioral half models the declared uniqueness with a minimal
    purpose-built fake (the in-memory FakeDSQL does not enforce unique
    constraints; the real enforcement is DSQL's, verified at the deploy stage).
    """
    # --- declared (schema contract) ---
    indexed = " ".join(" ".join(_statements()).lower().split())
    assert (
        "create unique index async uq_project_checklist_project_kind "
        "on project_checklist (customer_project_id, kind)" in indexed
    )
    assert (
        "create unique index async uq_project_customer_acceptance_project "
        "on project_customer_acceptance (customer_project_id)" in indexed
    )

    # --- behavioral: a duplicate (project, kind) / (project) is rejected ---
    import psycopg.errors

    class _UniqueGuard:
        """Minimal in-memory table enforcing one unique key (the declared
        invariant); a duplicate insert raises the same UniqueViolation the
        domain code catches."""

        def __init__(self, key: tuple[str, ...]) -> None:
            self._key = key
            self._rows: list[tuple[Any, ...]] = []

        def insert(self, row: dict[str, Any]) -> None:
            key = tuple(str(row[k]) for k in self._key)
            if any(
                tuple(str(r[i]) for i in range(len(self._key))) == key
                for r in self._rows
            ):
                raise psycopg.errors.UniqueViolation("duplicate key value")
            self._rows.append(key)

    # M17 — one checklist per project per kind.
    guard = _UniqueGuard(("customer_project_id", "kind"))
    guard.insert({"customer_project_id": "p-1", "kind": "handoff"})
    guard.insert(
        {"customer_project_id": "p-1", "kind": "closure"}
    )  # different kind — ok
    with pytest.raises(psycopg.errors.UniqueViolation):
        guard.insert({"customer_project_id": "p-1", "kind": "handoff"})  # duplicate

    # M21 — one acceptance per project.
    acc = _UniqueGuard(("customer_project_id",))
    acc.insert({"customer_project_id": "p-1"})
    with pytest.raises(psycopg.errors.UniqueViolation):
        acc.insert({"customer_project_id": "p-1"})


# ---------------------------------------------------------------------------
# add-project-documents-and-notes (tasks 2.1/2.2): the document header +
# immutable versions, the required-document configuration and the notes.
# ---------------------------------------------------------------------------


def test_documents_migrations_apply_in_order_within_the_allocated_range() -> None:
    """Task 2.1/2.2 verify: the fourteen files apply through the delivered
    runner in version order, numbered inside the factory's allocated range
    0060–0089, parent before child (header → version → requirement → note)."""
    files = sorted(p.name for p in MIGRATIONS_DIR.glob("00[6-8]*.sql"))
    assert files == [
        "0060_project_document.sql",
        "0061_idx_project_document_identity_uq.sql",
        "0062_idx_project_document_project.sql",
        "0063_idx_project_document_site.sql",
        "0064_idx_project_document_order.sql",
        "0065_idx_project_document_type.sql",
        "0066_project_document_version.sql",
        "0067_idx_project_document_version_document.sql",
        "0068_project_document_requirement.sql",
        "0069_idx_project_document_requirement_spec.sql",
        "0070_project_note.sql",
        "0071_idx_project_note_project_created.sql",
        "0072_idx_project_note_site.sql",
        "0073_idx_project_note_order.sql",
    ]
    # Every file is inside the allocated range.
    for name in files:
        number = int(name[:4])
        assert 60 <= number <= 89, f"{name} outside the 0060–0089 allocation"


def test_document_header_schema_guarantees_exist() -> None:
    """Task 2.1 / design › Data model: the versioning header — the normalized
    matching key, the scope triple with the at-most-one CHECK and the
    scope_key CHECK (the NULL-distinctness refinement), the current_version
    counter and the verified-JWT author."""
    header = " ".join(_table_statement("project_document").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in header
    assert "name text not null" in header
    assert "name_key text not null" in header
    assert "document_type text not null" in header
    assert (
        "customer_project_id uuid not null references project_customer_project(id)"
        in header
    )
    assert "site_id uuid references project_site(id)" in header
    assert "order_id uuid" in header
    assert "scope_key text not null" in header
    assert (
        "current_version integer not null default 0 check (current_version >= 0)"
        in header
    )
    assert "created_by text not null" in header
    # The at-most-one-of site/order CHECK and the scope_key derivation CHECK.
    assert "check (site_id is null or order_id is null)" in header
    assert "check (scope_key = 'project'" in header
    assert "scope_key = 'site:' || site_id::text" in header
    assert "scope_key = 'order:' || order_id::text" in header
    # No jsonb anywhere (DSQL rule 5).
    assert "jsonb" not in header


def test_document_version_schema_guarantees_exist() -> None:
    """Task 2.1 / design › Data model: the immutable version rows — the
    ``UNIQUE (document_id, version)`` second invariant layer, the stored
    (HEAD-verified) MIME/size/file name and the verified-JWT author."""
    version = " ".join(_table_statement("project_document_version").lower().split())
    assert "document_id uuid not null references project_document(id)" in version
    assert "version integer not null check (version >= 1)" in version
    assert "file_name text not null" in version
    assert "s3_key text not null" in version
    assert "mime_type text not null" in version
    assert "size_bytes bigint not null check (size_bytes >= 0)" in version
    assert "author text not null" in version
    assert (
        "constraint uq_project_document_version unique (document_id, version)"
        in version
    )
    assert "jsonb" not in version


def test_document_requirement_schema_guarantees_exist() -> None:
    """Task 2.2 / design › Data model / D5: the configuration row — the unique
    (spec-ref, type) pair, the enabled flag and **no FK** on the product-spec
    ref (another component owns it)."""
    requirement = " ".join(
        _table_statement("project_document_requirement").lower().split()
    )
    assert "product_specification_ref text not null" in requirement
    assert "document_type text not null" in requirement
    assert "enabled boolean not null default true" in requirement
    assert (
        "constraint uq_project_document_requirement unique "
        "(product_specification_ref, document_type)" in requirement
    )
    assert "references" not in requirement, "the spec ref has no foreign key"
    assert "jsonb" not in requirement


def test_note_schema_guarantees_exist() -> None:
    """Task 2.2 / design › Data model / D6: the immutable note — the 1..4000
    text CHECK (mirroring the contract), the scope triple with the at-most-one
    CHECK and the verified-JWT author."""
    note = " ".join(_table_statement("project_note").lower().split())
    assert "check (char_length(text) between 1 and 4000)" in note
    assert (
        "customer_project_id uuid not null references project_customer_project(id)"
        in note
    )
    assert "site_id uuid references project_site(id)" in note
    assert "order_id uuid" in note
    assert "author text not null" in note
    assert "check (site_id is null or order_id is null)" in note
    assert "jsonb" not in note


def test_documents_identity_indexes_are_unique_and_scope_key_is_checked() -> None:
    """Task 2.1 verify: the versioning invariant is declared as a **unique**
    index over the full identity (name_key, document_type, project, scope_key)
    — the scope_key refinement that makes the project-scope case collide at all
    (unique indexes treat NULLs as distinct)."""
    indexed = " ".join(" ".join(_statements()).lower().split())
    assert (
        "create unique index async project_document_identity_idx on project_document "
        "(name_key, document_type, customer_project_id, scope_key)" in indexed
    )


# ---------------------------------------------------------------------------
# add-four-date-model (task 4.1): the four-date column sets on project_order,
# project_order_item, project_milestone and project_site, the NOT VALID CHECK
# enums validated asynchronously, and the four derived-status / expected-
# completion indexes (migrations 0123–0144, allocated range 0123–0144).
# ---------------------------------------------------------------------------

FOUR_DATE_MIGRATIONS = [
    "0123_alter_project_order_four_dates.sql",
    "0124_ck_project_order_lead_time_days.sql",
    "0125_validate_ck_project_order_lead_time_days.sql",
    "0126_alter_project_order_item_four_dates.sql",
    "0127_ck_project_order_item_sla_basis_source.sql",
    "0128_validate_ck_project_order_item_sla_basis_source.sql",
    "0129_ck_project_order_item_derived_status.sql",
    "0130_validate_ck_project_order_item_derived_status.sql",
    "0131_alter_project_milestone_four_dates.sql",
    "0132_ck_project_milestone_sla_basis_source.sql",
    "0133_validate_ck_project_milestone_sla_basis_source.sql",
    "0134_ck_project_milestone_derived_status.sql",
    "0135_validate_ck_project_milestone_derived_status.sql",
    "0136_alter_project_site_four_dates.sql",
    "0137_ck_project_site_sla_basis_source.sql",
    "0138_validate_ck_project_site_sla_basis_source.sql",
    "0139_ck_project_site_derived_status.sql",
    "0140_validate_ck_project_site_derived_status.sql",
    "0141_idx_project_milestone_derived_status.sql",
    "0142_idx_project_order_item_derived_status.sql",
    "0143_idx_project_site_derived_status.sql",
    "0144_idx_project_order_expected_completion.sql",
]

#: The eleven columns added to ``project_order_item`` (0126) and the same set
#: added to ``project_milestone`` (0131) — the four dates, SLA basis + source,
#: derived status and the four PM forecast-override columns.
ITEM_FOUR_DATE_COLUMNS = (
    "add column requested_date timestamptz",
    "add column committed_date timestamptz",
    "add column computed_forecast_date timestamptz",
    "add column actual_date timestamptz",
    "add column sla_basis_date timestamptz",
    "add column sla_basis_source text",
    "add column derived_status text",
    "add column forecast_override_date timestamptz",
    "add column forecast_override_reason text",
    "add column forecast_override_actor text",
    "add column forecast_override_at timestamptz",
)

#: The seven-value project-management derived-status vocabulary (ADR-0042).
DERIVED_STATUS_VALUES = (
    "('complete','cancelled','rejected','jeopardyheld','overdue','atrisk','ontrack')"
)


def _flattened_migration(name: str) -> str:
    path = MIGRATIONS_DIR / name
    if not path.exists():
        return ""
    body = _strip_comments(path.read_text(encoding="utf-8"))
    return " ".join(body.lower().split()).removesuffix(";")


def test_four_date_migrations_apply_in_order_within_the_allocated_range() -> None:
    """Task 4.1 verify: the twenty-two files apply through the delivered runner
    in version order, numbered inside the allocated range 0123–0144 (next free
    0145), one DDL per file, no CREATE TYPE, no jsonb index and no TTL."""
    files = sorted(
        p.name for p in MIGRATIONS_DIR.glob("*.sql") if 123 <= int(p.name[:4]) <= 144
    )
    assert files == FOUR_DATE_MIGRATIONS
    assert len(files) == 22
    for name in FOUR_DATE_MIGRATIONS:
        number = int(name[:4])
        assert 123 <= number <= 144, f"{name} outside the 0123–0144 allocation"
        stmt = _flattened_migration(name)
        assert "create type" not in stmt
        if stmt.startswith(("create index async", "create unique index async")):
            assert "jsonb" not in stmt, f"{name}: jsonb must not be indexed"
        assert "ttl" not in stmt, f"{name}: no TTL column may be added"


def test_project_order_four_date_columns_are_added_nullable() -> None:
    """0123 / design › project-management DDL: the order snapshot columns —
    acceptance date, lead-time snapshot, committed date and opaque product
    dependencies — added nullable with no NOT NULL or DEFAULT (DSQL)."""
    flat = _flattened_migration("0123_alter_project_order_four_dates.sql")
    assert flat.startswith("alter table project_order")
    for column in (
        "add column acceptance_date timestamptz",
        "add column lead_time_days integer",
        "add column expected_completion_date timestamptz",
        "add column product_dependencies jsonb",
    ):
        assert column in flat, f"missing {column}"
    assert "not null" not in flat
    assert "default" not in flat


def test_project_order_lead_time_days_check_is_not_valid_then_validated() -> None:
    """0124–0125: the lead-time bounds CHECK (1..365, NULL allowed for legacy
    rows) is added NOT VALID and validated asynchronously."""
    add = _flattened_migration("0124_ck_project_order_lead_time_days.sql")
    assert (
        "alter table project_order add constraint ck_project_order_lead_time_days"
        in add
    )
    assert (
        "check (lead_time_days is null or "
        "(lead_time_days >= 1 and lead_time_days <= 365))" in add
    )
    assert "not valid" in add
    validate = _flattened_migration("0125_validate_ck_project_order_lead_time_days.sql")
    assert validate == (
        "alter table async project_order validate constraint "
        "ck_project_order_lead_time_days"
    )


def test_project_order_item_four_date_columns_are_added_nullable() -> None:
    """0126 / design › project-management DDL: the site-service four dates,
    SLA basis + source, derived status and forecast-override columns."""
    flat = _flattened_migration("0126_alter_project_order_item_four_dates.sql")
    assert flat.startswith("alter table project_order_item")
    for column in ITEM_FOUR_DATE_COLUMNS:
        assert column in flat, f"missing {column}"
    assert "not null" not in flat
    assert "default" not in flat


def test_project_milestone_four_date_columns_match_the_item_column_set() -> None:
    """0131 / design › project-management DDL: the milestone gains the same
    eleven-column set as the order item (``due_date`` stays requested,
    ``achieved_at`` stays actual)."""
    flat = _flattened_migration("0131_alter_project_milestone_four_dates.sql")
    assert flat.startswith("alter table project_milestone")
    for column in ITEM_FOUR_DATE_COLUMNS:
        assert column in flat, f"missing {column}"
    assert "not null" not in flat
    assert "default" not in flat


def test_project_site_four_date_columns_and_site_lead_time_are_added() -> None:
    """0136 / design › project-management DDL: the site-level aggregates —
    four dates, SLA basis + source, site lead time and derived status."""
    flat = _flattened_migration("0136_alter_project_site_four_dates.sql")
    assert flat.startswith("alter table project_site")
    for column in (
        "add column requested_date timestamptz",
        "add column committed_date timestamptz",
        "add column computed_forecast_date timestamptz",
        "add column actual_date timestamptz",
        "add column sla_basis_date timestamptz",
        "add column sla_basis_source text",
        "add column site_lead_time_days integer",
        "add column derived_status text",
    ):
        assert column in flat, f"missing {column}"
    assert "not null" not in flat
    assert "default" not in flat


def test_sla_basis_source_checks_follow_the_not_valid_pattern() -> None:
    """0127/0128, 0132/0133, 0137/0138: the two-value SLA-source CHECK
    ``('committed','leadTimeFallback')`` on order item, milestone and site is
    added NOT VALID and validated asynchronously."""
    for table, add_file, validate_file in (
        (
            "project_order_item",
            "0127_ck_project_order_item_sla_basis_source.sql",
            "0128_validate_ck_project_order_item_sla_basis_source.sql",
        ),
        (
            "project_milestone",
            "0132_ck_project_milestone_sla_basis_source.sql",
            "0133_validate_ck_project_milestone_sla_basis_source.sql",
        ),
        (
            "project_site",
            "0137_ck_project_site_sla_basis_source.sql",
            "0138_validate_ck_project_site_sla_basis_source.sql",
        ),
    ):
        constraint = f"ck_{table}_sla_basis_source"
        add = _flattened_migration(add_file)
        assert f"alter table {table} add constraint {constraint}" in add
        assert "check (sla_basis_source in ('committed','leadtimefallback'))" in add
        assert "not valid" in add
        validate = _flattened_migration(validate_file)
        assert validate == (
            f"alter table async {table} validate constraint {constraint}"
        )


def test_derived_status_checks_use_the_seven_value_vocabulary() -> None:
    """0129/0130, 0134/0135, 0139/0140: the seven-value derived-status CHECK
    on order item, milestone and site is added NOT VALID and validated
    asynchronously (NULL legacy rows pass the CHECK)."""
    for table, add_file, validate_file in (
        (
            "project_order_item",
            "0129_ck_project_order_item_derived_status.sql",
            "0130_validate_ck_project_order_item_derived_status.sql",
        ),
        (
            "project_milestone",
            "0134_ck_project_milestone_derived_status.sql",
            "0135_validate_ck_project_milestone_derived_status.sql",
        ),
        (
            "project_site",
            "0139_ck_project_site_derived_status.sql",
            "0140_validate_ck_project_site_derived_status.sql",
        ),
    ):
        constraint = f"ck_{table}_derived_status"
        add = _flattened_migration(add_file)
        assert f"alter table {table} add constraint {constraint}" in add
        assert f"check (derived_status in {DERIVED_STATUS_VALUES})" in add
        assert "not valid" in add
        validate = _flattened_migration(validate_file)
        assert validate == (
            f"alter table async {table} validate constraint {constraint}"
        )


def test_four_date_indexes_are_async_and_cover_the_filter_and_committed_date() -> None:
    """0141–0144: the derived-status filter indexes on milestone, order item
    and site plus the order expected-completion (committed date) index."""
    assert _flattened_migration("0141_idx_project_milestone_derived_status.sql") == (
        "create index async project_milestone_derived_status_idx "
        "on project_milestone (derived_status)"
    )
    assert _flattened_migration("0142_idx_project_order_item_derived_status.sql") == (
        "create index async project_order_item_derived_status_idx "
        "on project_order_item (derived_status)"
    )
    assert _flattened_migration("0143_idx_project_site_derived_status.sql") == (
        "create index async project_site_derived_status_idx "
        "on project_site (derived_status)"
    )
    assert _flattened_migration("0144_idx_project_order_expected_completion.sql") == (
        "create index async project_order_expected_completion_idx "
        "on project_order (expected_completion_date)"
    )


# ---------------------------------------------------------------------------
# add-project-hierarchy-model (task 1.1): the rollout group, release and
# release-site tables, the site release lifecycle columns, the NOT VALID
# constraint + async validation pair, the re-runnable backfill and the five
# async indexes (amended design › Data model, blocker D1; allocation
# 0145–0159, one DDL statement per file).
# ---------------------------------------------------------------------------

HIERARCHY_MIGRATION_FILES = [
    "0145_project_rollout_group.sql",
    "0146_project_release.sql",
    "0147_project_release_site.sql",
    "0148_project_site_release_state.sql",
    "0149_project_site_rollout_group_id.sql",
    "0150_ck_project_site_release_state.sql",
    "0151_fk_project_site_rollout_group.sql",
    "0152_validate_ck_project_site_release_state.sql",
    "0153_validate_fk_project_site_rollout_group.sql",
    "0154_backfill_project_site_release_state.sql",
    "0155_idx_project_rollout_group_project.sql",
    "0156_idx_project_release_group.sql",
    "0157_idx_project_release_project.sql",
    "0158_idx_project_site_release_state.sql",
    "0159_idx_project_site_rollout_group.sql",
]


def test_hierarchy_migrations_apply_in_order_within_the_allocated_range() -> None:
    """Task 1.1 verify / amended design › Data model (blocker D1): the fifteen
    files apply through the delivered runner in version order, numbered
    contiguously inside the allocated 0145–0159 block (one DDL statement per
    file)."""
    files = sorted(
        p.name for p in MIGRATIONS_DIR.glob("*.sql") if 145 <= int(p.name[:4]) <= 159
    )
    assert files == HIERARCHY_MIGRATION_FILES
    assert [int(name[:4]) for name in files] == list(range(145, 160))
    for name in files:
        assert 145 <= int(name[:4]) <= 159, f"{name} outside the 0145–0159 allocation"


def test_rollout_group_schema_guarantees_exist() -> None:
    """Design › Data model: project_rollout_group — a sub-project of a customer
    project with an optional own project manager and the non-empty-name CHECK
    (whitespace-only names rejected; review-focus item 2)."""
    group = " ".join(_table_statement("project_rollout_group").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in group
    assert (
        "customer_project_id uuid not null references project_customer_project(id)"
        in group
    )
    assert "customer_external_id text not null" in group
    assert "name text not null" in group
    assert "own_pm_user_id text" in group
    assert "own_pm_user_id text not null" not in group, "own PM must be nullable"
    assert "created_at timestamptz not null default now()" in group
    assert "updated_at timestamptz not null default now()" in group
    assert (
        "constraint ck_project_rollout_group_name "
        "check (length(btrim(name)) > 0)" in group
    )


def test_release_schema_guarantees_exist() -> None:
    """Design › Data model: project_release — an execution batch owned by one
    rollout group; state is text + CHECK (no CREATE TYPE), released_at becomes
    the release timestamp."""
    release = " ".join(_table_statement("project_release").lower().split())
    assert "id uuid primary key default gen_random_uuid()" in release
    assert (
        "rollout_group_id uuid not null references project_rollout_group(id)" in release
    )
    assert (
        "customer_project_id uuid not null references project_customer_project(id)"
        in release
    )
    assert "state text not null default 'pending'" in release
    assert "released_at timestamptz" in release
    assert "released_at timestamptz not null" not in release
    assert "created_at timestamptz not null default now()" in release
    assert "updated_at timestamptz not null default now()" in release
    assert (
        "constraint ck_project_release_state "
        "check (state in ('pending', 'released'))" in release
    )


def test_release_site_schema_guarantees_exist() -> None:
    """Design › Data model: project_release_site — composite PK plus
    UNIQUE (site_id), so a site is in at most one release."""
    membership = " ".join(_table_statement("project_release_site").lower().split())
    assert "release_id uuid not null references project_release(id)" in membership
    assert "site_id uuid not null references project_site(id)" in membership
    assert "created_at timestamptz not null default now()" in membership
    assert "primary key (release_id, site_id)" in membership
    assert "constraint uq_project_release_site_site unique (site_id)" in membership


def test_site_release_lifecycle_add_columns_are_plain_and_nullable() -> None:
    """Amended design › Data model + ADR-0046 (blocker D1): DSQL rejects ANY
    inline column constraint on ADD COLUMN (SQLSTATE 0A000), so release_state
    and rollout_group_id are added by plain nullable ADD COLUMN statements —
    no CHECK, no REFERENCES, no NOT NULL/DEFAULT inline."""
    site_alters = _alter_statements("project_site")
    # The four-date columns (0136) share the table; only the lifecycle columns
    # are in scope here.
    add_columns = [
        s
        for s in site_alters
        if "add column release_state" in s.lower()
        or "add column rollout_group_id" in s.lower()
    ]
    assert len(add_columns) == 2, "0148/0149 add the two columns once each"

    release_state = [s for s in add_columns if "add column release_state" in s.lower()]
    assert len(release_state) == 1, "0148 must add release_state once"
    assert " ".join(release_state[0].lower().split()) == (
        "alter table project_site add column release_state text;"
    )

    rollout_group = [
        s for s in add_columns if "add column rollout_group_id" in s.lower()
    ]
    assert len(rollout_group) == 1, "0149 must add rollout_group_id once"
    assert " ".join(rollout_group[0].lower().split()) == (
        "alter table project_site add column rollout_group_id uuid;"
    )

    for stmt in add_columns:
        flat = " ".join(stmt.lower().split())
        assert "not null" not in flat, "ADD COLUMN must not carry NOT NULL (DSQL)"
        assert "default" not in flat, "ADD COLUMN must not carry DEFAULT (DSQL)"
        assert "constraint" not in flat, (
            "ADD COLUMN must not carry an inline constraint (DSQL 0A000)"
        )
        assert "check" not in flat, "ADD COLUMN must not carry an inline CHECK (0A000)"
        assert "references" not in flat, (
            "ADD COLUMN must not carry an inline FK (0A000)"
        )
        assert "unique" not in flat, "ADD COLUMN must not carry UNIQUE (0A000)"


def test_site_release_state_check_is_added_not_valid_and_validated_async() -> None:
    """Amended design › Data model (blocker D1) + the 0116/0117 precedent: the
    release_state CHECK is added NOT VALID (0150; applies to new writes), then
    validated as an async DSQL job (0152)."""
    statements = [" ".join(s.lower().split()) for s in _statements()]
    add_check = [
        s
        for s in statements
        if s.startswith("alter table project_site add constraint")
        and "ck_project_site_release_state" in s
    ]
    assert len(add_check) == 1, "0150 must add the release_state CHECK once"
    assert "not valid" in add_check[0]
    assert (
        "alter table project_site add constraint ck_project_site_release_state "
        "check (release_state in ('unreleased', 'released')) not valid" in add_check[0]
    )

    validate = [
        s
        for s in statements
        if s.startswith("alter table async project_site validate constraint")
        and "ck_project_site_release_state" in s
    ]
    assert validate == [
        (
            "alter table async project_site validate constraint "
            "ck_project_site_release_state;"
        )
    ]


def test_site_rollout_group_fk_is_added_not_valid_and_validated_async() -> None:
    """Amended design › Data model (blocker D1): the rollout_group FK is added
    NOT VALID (0151; applies to new writes), then validated asynchronously by
    0153."""
    statements = [" ".join(s.lower().split()) for s in _statements()]
    add_fk = [
        s
        for s in statements
        if s.startswith("alter table project_site add constraint")
        and "fk_project_site_rollout_group" in s
    ]
    assert len(add_fk) == 1, "0151 must add the rollout_group FK once"
    assert "not valid" in add_fk[0]
    assert (
        "alter table project_site add constraint fk_project_site_rollout_group "
        "foreign key (rollout_group_id) references project_rollout_group(id) "
        "not valid" in add_fk[0]
    )

    validate = [
        s
        for s in statements
        if s.startswith("alter table async project_site validate constraint")
        and "fk_project_site_rollout_group" in s
    ]
    assert validate == [
        (
            "alter table async project_site validate constraint "
            "fk_project_site_rollout_group;"
        )
    ]


def test_hierarchy_validations_run_before_the_backfill() -> None:
    """Task 1.1 verify / amended design › Data model: the async validations
    (0152 CHECK, 0153 FK) run before the backfill (0154) — existing rows are
    NULL and NULL passes the CHECK (NULL IN (…) is UNKNOWN), so validation
    always succeeds; the backfill then sets a CHECK-allowed value."""
    numbers = {name: int(name[:4]) for name in HIERARCHY_MIGRATION_FILES}
    assert (
        numbers["0148_project_site_release_state.sql"]
        < numbers["0150_ck_project_site_release_state.sql"]
    )
    assert (
        numbers["0150_ck_project_site_release_state.sql"]
        < numbers["0152_validate_ck_project_site_release_state.sql"]
    )
    assert (
        numbers["0152_validate_ck_project_site_release_state.sql"]
        < numbers["0154_backfill_project_site_release_state.sql"]
    )
    assert (
        numbers["0153_validate_fk_project_site_rollout_group.sql"]
        < numbers["0154_backfill_project_site_release_state.sql"]
    )

    statements = [" ".join(s.lower().split()) for s in _statements()]
    check = next(
        s for s in statements if "ck_project_site_release_state" in s and "check" in s
    )
    backfill = next(s for s in statements if s.startswith("update project_site"))
    assert "check (release_state in ('unreleased', 'released'))" in check
    assert "set release_state = 'released'" in backfill
    assert "'released'" in check, "the backfilled value is CHECK-allowed"


def test_hierarchy_async_indexes_exist() -> None:
    """Task 1.1 verify / amended design › Data model: the five plain CREATE
    INDEX ASYNC statements (0155–0159) over the typed filter columns."""
    statements = " ".join(" ".join(_statements()).lower().split())
    for expected in (
        (
            "create index async project_rollout_group_project_idx "
            "on project_rollout_group (customer_project_id)"
        ),
        (
            "create index async project_release_group_idx "
            "on project_release (rollout_group_id)"
        ),
        (
            "create index async project_release_project_idx "
            "on project_release (customer_project_id)"
        ),
        (
            "create index async project_site_release_state_idx "
            "on project_site (release_state)"
        ),
        (
            "create index async project_site_rollout_group_idx "
            "on project_site (rollout_group_id)"
        ),
    ):
        assert statements.count(expected) == 1, (
            f"expected exactly one async index: {expected!r}"
        )


def test_backfill_sets_pre_existing_sites_released_without_events_or_audit() -> None:
    """Task 1.1 verify (threat-model T4/R2, code-review carry-forward 5):
    0154 is the re-runnable DML backfill — pre-existing sites (release_state
    NULL) become 'released', the migration writes only project_site (no outbox
    row, no audit entry) and a second run is a no-op."""
    from fakedb import FakeDSQL

    body = _strip_comments(
        (MIGRATIONS_DIR / "0154_backfill_project_site_release_state.sql").read_text(
            encoding="utf-8"
        )
    )
    flat = " ".join(body.lower().split())
    assert flat == (
        "update project_site set release_state = 'released' "
        "where release_state is null;"
    )

    conn = FakeDSQL()
    conn.seed(
        "project_site",
        [
            {"id": "site-a", "site_code": "A", "release_state": None},
            {"id": "site-b", "site_code": "B", "release_state": None},
            {"id": "site-c", "site_code": "C", "release_state": "released"},
        ],
    )

    with conn.transaction():
        first = conn.execute(body)
    assert first.rowcount == 2
    states = {row["id"]: row["release_state"] for row in conn.tables["project_site"]}
    assert states == {
        "site-a": "released",
        "site-b": "released",
        "site-c": "released",
    }
    # No event and no audit entry: the backfill writes only project_site.
    assert conn.tables.get("project_outbox", []) == []
    assert conn.tables.get("project_audit_record", []) == []
    assert [sql for sql, _ in conn.executed if "insert" in sql.lower()] == []

    # A second backfill run is a no-op.
    with conn.transaction():
        second = conn.execute(body)
    assert second.rowcount == 0
    states_after = {
        row["id"]: row["release_state"] for row in conn.tables["project_site"]
    }
    assert states_after == states


class _TransactionRecorder:
    """Wraps ``FakeExecutor`` and records the SQL executed inside each
    transaction (proving one migration statement per committed transaction)."""

    def __init__(self, inner: FakeExecutor) -> None:
        self._inner = inner
        self.transactions: list[list[str]] = []
        self._current: list[str] | None = None

    def execute(self, sql: str, params: Any = None) -> Any:
        if self._current is not None:
            self._current.append(sql)
        return self._inner.execute(sql, params)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._current = []
        try:
            with self._inner.transaction():
                yield
        finally:
            tx = self._current or []
            self._current = None
            self.transactions.append(list(tx))


def test_hierarchy_migrations_commit_each_file_in_its_own_transaction() -> None:
    """Task 1.1 verify: ``galaxy_common.db.migrate`` runs each migration file's
    single statement in its own transaction (DSQL rule 9) and a re-run applies
    nothing (the schema_migrations ledger skips every version)."""
    files = _migration_files()
    index_jobs = [f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    inner = FakeExecutor(index_job_ids=index_jobs)
    conn = _TransactionRecorder(inner)

    applied = migrate(conn, MIGRATIONS_DIR)
    assert applied == [path.stem for path in files]

    for name in HIERARCHY_MIGRATION_FILES:
        content = (MIGRATIONS_DIR / name).read_text(encoding="utf-8")
        assert any(len(tx) == 1 and tx[0] == content for tx in conn.transactions), (
            f"{name} was not executed as one statement in its own transaction"
        )
    assert inner.rolled_back == []

    # A re-run applies nothing.
    assert migrate(conn, MIGRATIONS_DIR) == []


# ---------------------------------------------------------------------------
# assign-projects-through-user-groups (task 2.1): migrations 0160–0169 —
# the group owner column, the two exactly-one CHECKs (NOT VALID + async
# validation), the two partial indexes, the DROP INDEX, the history/rule
# group columns and the nullable person targets. Allocation 0160–0169, one
# DDL statement per file.
#
# DSQL forms verified against the current Aurora DSQL ALTER TABLE reference
# (alter-table-syntax-support.html): ``ADD table_constraint NOT VALID`` with
# ``CHECK (expression)`` — a general boolean expression over the row, so a
# two-column CHECK is accepted — plus ``ALTER TABLE ASYNC … VALIDATE
# CONSTRAINT`` (also the delivered 0116/0117, 0150/0152 and inventory-sync
# 0025/0026 / integration-hub 0014/0015 precedent). ``DROP INDEX`` is in the
# supported DDL command list and removes an index (async-index docs).
# Recorded fallbacks (design › Data model › DSQL migrations): if a two-column
# CHECK is refused, enforce the invariant inside the single conditional UPDATE
# plus an in-transaction validation read and keep the column pair; if the DROP
# INDEX form is refused, the delivered index stays and is harmless.
# ---------------------------------------------------------------------------

GROUP_OWNER_MIGRATION_FILES = [
    "0160_project_customer_project_owner_group_id.sql",
    "0161_ck_project_customer_project_one_owner.sql",
    "0162_validate_ck_project_customer_project_one_owner.sql",
    "0163_idx_project_customer_project_group_queue.sql",
    "0164_idx_project_customer_project_unassigned_v2.sql",
    "0165_drop_idx_project_customer_project_unassigned.sql",
    "0166_project_assignment_history_group_owner.sql",
    "0167_project_assignment_rule_target_group.sql",
    "0168_ck_project_assignment_rule_one_target.sql",
    "0169_validate_ck_project_assignment_rule_one_target.sql",
]


def test_group_owner_migrations_apply_in_order_within_the_allocated_range() -> None:
    """Task 2.1 verify: the ten files apply through the delivered runner in
    version order, numbered contiguously inside the allocated 0160–0169 block
    (one DDL statement per file, next free 0170)."""
    files = sorted(
        p.name for p in MIGRATIONS_DIR.glob("*.sql") if 160 <= int(p.name[:4]) <= 169
    )
    assert files == GROUP_OWNER_MIGRATION_FILES
    assert [int(name[:4]) for name in files] == list(range(160, 170))
    for name in GROUP_OWNER_MIGRATION_FILES:
        path = MIGRATIONS_DIR / name
        assert path.exists(), f"missing migration {name}"
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{name}: expected one statement"
        assert body.endswith(";"), f"{name}: statement must end with ';'"


def test_owner_group_column_is_added_plain_and_nullable() -> None:
    """0160 / design › D1: project_customer_project gains the nullable
    owner_group_id uuid beside owner_user_id — plain ADD COLUMN (DSQL rejects
    NOT NULL/DEFAULT and any inline constraint on ADD COLUMN), no
    cross-component FK (same convention as owner_user_id)."""
    flat = _flattened_migration("0160_project_customer_project_owner_group_id.sql")
    assert flat == "alter table project_customer_project add column owner_group_id uuid"
    assert "not null" not in flat
    assert "default" not in flat
    assert "references" not in flat, "owner_group_id carries no cross-component FK"
    assert "constraint" not in flat


def test_one_owner_check_is_added_not_valid_and_validated_async() -> None:
    """0161–0162 / design › D1 and Global constraints: the one-owner invariant
    CHECK (owner_user_id IS NULL OR owner_group_id IS NULL) is added NOT VALID
    (applies to new writes immediately; every existing row has owner_group_id
    NULL so validation always succeeds) and validated asynchronously by 0162."""
    add = _flattened_migration("0161_ck_project_customer_project_one_owner.sql")
    assert add == (
        "alter table project_customer_project "
        "add constraint ck_project_customer_project_one_owner "
        "check (owner_user_id is null or owner_group_id is null) not valid"
    )
    validate = _flattened_migration(
        "0162_validate_ck_project_customer_project_one_owner.sql"
    )
    assert validate == (
        "alter table async project_customer_project "
        "validate constraint ck_project_customer_project_one_owner"
    )


def test_group_queue_and_unassigned_v2_indexes_are_partial_and_async() -> None:
    """0163–0164 / design › D1, D5, Query plan: the two partial CREATE INDEX
    ASYNC definitions are asserted verbatim — the group queue index on
    (owner_group_id, created_at) WHERE owner_group_id IS NOT NULL and the
    shared unassigned-queue v2 index on (created_at) WHERE owner_user_id IS
    NULL AND owner_group_id IS NULL."""
    assert _flattened_migration(
        "0163_idx_project_customer_project_group_queue.sql"
    ) == (
        "create index async idx_project_customer_project_group_queue "
        "on project_customer_project (owner_group_id, created_at) "
        "where owner_group_id is not null"
    )
    assert _flattened_migration(
        "0164_idx_project_customer_project_unassigned_v2.sql"
    ) == (
        "create index async idx_project_customer_project_unassigned_v2 "
        "on project_customer_project (created_at) "
        "where owner_user_id is null and owner_group_id is null"
    )


def test_superseded_unassigned_index_is_dropped() -> None:
    """0165 / design › Data model: the superseded partial index
    idx_project_customer_project_unassigned (0040) is dropped by its own
    DROP INDEX statement (DSQL supports DROP INDEX). Recorded fallback: if the
    runner or local subset refused the drop, the delivered index stays and is
    harmless — the v2 predicate is a subset of its rows."""
    flat = _flattened_migration("0165_drop_idx_project_customer_project_unassigned.sql")
    assert flat == "drop index idx_project_customer_project_unassigned"


def test_assignment_history_gains_group_columns_and_person_owner_nullable() -> None:
    """0166 / design › D1, Migration Plan: project_assignment_history gains
    owner_group_id and previous_owner_group_id (plain nullable ADD COLUMN) and
    owner_user_id becomes nullable (a group-owned assignment records no person
    owner) by ALTER COLUMN … DROP NOT NULL."""
    flat = _flattened_migration("0166_project_assignment_history_group_owner.sql")
    assert flat == (
        "alter table project_assignment_history "
        "add column owner_group_id uuid, "
        "add column previous_owner_group_id uuid, "
        "alter column owner_user_id drop not null"
    )
    assert "add column owner_group_id uuid" in flat
    assert "add column previous_owner_group_id uuid" in flat
    assert "alter column owner_user_id drop not null" in flat
    # Every ADD COLUMN clause is plain and nullable (no DSQL-rejected forms).
    for clause in re.findall(r"add\s+column\b[^,;]*", flat):
        assert "not null" not in clause, clause
        assert "default" not in clause, clause
        assert "constraint" not in clause, clause
        assert "check" not in clause, clause
        assert "references" not in clause, clause


def test_assignment_rule_gains_group_target_and_target_user_nullable() -> None:
    """0167 / design › D8, Migration Plan: project_assignment_rule gains
    target_group_id uuid (plain nullable ADD COLUMN) and target_user_id becomes
    nullable (a group-target rule names no person) by ALTER COLUMN … DROP NOT
    NULL."""
    flat = _flattened_migration("0167_project_assignment_rule_target_group.sql")
    assert flat == (
        "alter table project_assignment_rule "
        "add column target_group_id uuid, "
        "alter column target_user_id drop not null"
    )
    assert "add column target_group_id uuid" in flat
    assert "alter column target_user_id drop not null" in flat
    for clause in re.findall(r"add\s+column\b[^,;]*", flat):
        assert "not null" not in clause, clause
        assert "default" not in clause, clause
        assert "constraint" not in clause, clause
        assert "check" not in clause, clause
        assert "references" not in clause, clause


def test_assignment_rule_one_target_check_is_added_not_valid_and_validated() -> None:
    """0168–0169 / design › D8 and Global constraints: exactly one of
    target_user_id or target_group_id is set — the two-column CHECK is added
    NOT VALID (the delivered rules all carry target_user_id and a NULL
    target_group_id, so validation always succeeds) and validated
    asynchronously by 0169."""
    add = _flattened_migration("0168_ck_project_assignment_rule_one_target.sql")
    assert add == (
        "alter table project_assignment_rule "
        "add constraint ck_project_assignment_rule_one_target "
        "check ((target_user_id is not null and target_group_id is null) "
        "or (target_user_id is null and target_group_id is not null)) not valid"
    )
    validate = _flattened_migration(
        "0169_validate_ck_project_assignment_rule_one_target.sql"
    )
    assert validate == (
        "alter table async project_assignment_rule "
        "validate constraint ck_project_assignment_rule_one_target"
    )


def test_group_owner_migrations_avoid_the_unsupported_dsql_forms() -> None:
    """Task 2.1 verify: every file in the 0160–0169 block avoids the
    unsupported DSQL forms — no CREATE TYPE, no TRUNCATE, no temporary table,
    no sequence, no jsonb index, no ON DELETE CASCADE, no cross-component FK
    and no SQL interpolation."""
    for name in GROUP_OWNER_MIGRATION_FILES:
        stmt = _flattened_migration(name)
        assert stmt, f"{name}: empty statement"
        assert not stmt.startswith("create type"), f"{name}: CREATE TYPE"
        assert not stmt.startswith("truncate"), f"{name}: TRUNCATE"
        assert "temporary" not in stmt, f"{name}: temporary table"
        assert "create temp" not in stmt, f"{name}: temp table"
        assert "create sequence" not in stmt, f"{name}: sequence"
        assert "cascade" not in stmt, f"{name}: ON DELETE CASCADE"
        assert "references " not in stmt, f"{name}: foreign key"
        assert "jsonb" not in stmt, f"{name}: jsonb"
        assert "{" not in stmt and "%" not in stmt, f"{name}: interpolation"


def test_group_owner_migrations_commit_each_file_in_its_own_transaction() -> None:
    """Task 2.1 verify: the ten files apply through the delivered runner in
    order, each as one statement in its own transaction, and a re-run applies
    nothing (the schema_migrations ledger skips every version)."""
    files = _migration_files()
    index_jobs = [f"job-{i}" for i in range(EXPECTED_ASYNC_INDEXES)]
    inner = FakeExecutor(index_job_ids=index_jobs)
    conn = _TransactionRecorder(inner)

    applied = migrate(conn, MIGRATIONS_DIR)
    assert applied == [path.stem for path in files]

    for name in GROUP_OWNER_MIGRATION_FILES:
        content = (MIGRATIONS_DIR / name).read_text(encoding="utf-8")
        assert any(len(tx) == 1 and tx[0] == content for tx in conn.transactions), (
            f"{name} was not executed as one statement in its own transaction"
        )
    assert inner.rolled_back == []

    # A re-run applies nothing.
    assert migrate(conn, MIGRATIONS_DIR) == []
