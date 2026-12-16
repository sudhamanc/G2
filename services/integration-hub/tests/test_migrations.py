"""Migration tests for the integration-hub tables (task 2.1, design §2.1).

Three layers, per the task's verify criteria:

1. **Schema assertions** — every migration file is one DSQL-conformant DDL
   statement; the typed filter columns (``kind``/``mode``/``health_status``
   on ``hub_system``, ``status``/``direction``/``system_id`` on
   ``hub_mapping``, ``mode`` on ``hub_caller``) exist as text columns with
   CHECK enums (DSQL has no CREATE TYPE); the jsonb config blobs are never
   indexed; ``hub_system_version`` is append-only — no migration carries an
   UPDATE/DELETE/TRUNCATE statement against it (or any DML at all);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the seven async index jobs, and a re-run applies nothing (the delivered
   runner is the same one the deploy-time custom resource uses);
3. **DSQL unsupported syntax absent** — no CREATE TYPE, TRUNCATE, temp
   tables or extensions anywhere.
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

#: The hub tables the design's data model defines (design §2.1 + the
#: add-appointment-flowback data model: hub_notification, hub_outbox).
EXPECTED_TABLES = {
    "hub_system",
    "hub_system_version",
    "hub_mapping",
    "hub_openapi",
    "hub_caller",
    "hub_notification",
    "hub_outbox",
}

#: The async index statements (design §2.1's six + the hub_caller client_id
#: index + the add-appointment-flowback two: the dedupe unique key and the
#: hub_outbox published_at index — the latter derives from OUTBOX_DDL).
EXPECTED_ASYNC_INDEXES = 9

#: The CHECK enums the typed filter columns must carry (design §2.1).
EXPECTED_CHECKS = {
    "hub_system": (
        "check (kind in ('fulfillment','billing','inventory','party','cpq'))",
        "check (mode in ('simulator','live'))",
        "check (health_status in ('healthy','unhealthy','unknown'))",
    ),
    "hub_system_version": ("check (action in ('created','updated','deleted'))",),
    "hub_mapping": (
        "check (direction in ('request','response'))",
        "check (status in ('proposed','active','retired'))",
    ),
    "hub_openapi": ("check (format in ('json','yaml'))",),
    "hub_caller": ("check (mode in ('durable','http'))",),
}

#: The typed filter/sort columns per table (jsonb is never filtered on).
EXPECTED_TYPED_COLUMNS = {
    "hub_system": ("kind", "mode", "health_status", "health_checked_at"),
    "hub_system_version": ("system_id", "version", "action", "actor", "created_at"),
    "hub_mapping": ("id", "version", "system_id", "direction", "status"),
    "hub_openapi": ("system_id", "version", "format", "created_at"),
    "hub_caller": ("component", "client_id", "mode", "enabled"),
}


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
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(f"create table {table} ")
    )


# --------------------------------------------------------------------------
# 1. Schema assertions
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
            head = stmt.split("(", 1)[0].split()
            # ``CREATE TABLE IF NOT EXISTS <name>`` (the outbox DDL form) —
            # skip the IF NOT EXISTS words.
            name = head[2] if head[2].lower() != "if" else head[5]
            created.add(name.strip())
    assert created == EXPECTED_TABLES


def test_typed_filter_columns_exist() -> None:
    """Every field filtered or sorted is a typed column (DSQL rule 5)."""
    for table, columns in EXPECTED_TYPED_COLUMNS.items():
        stmt = _table_statement(table)
        lowered = " ".join(stmt.lower().split())
        for column in columns:
            assert re.search(rf"\b{column}\b", lowered), (
                f"{table}: typed filter column {column!r} missing"
            )


def test_check_enums_cover_the_design_values() -> None:
    for table, checks in EXPECTED_CHECKS.items():
        stmt = " ".join(_table_statement(table).lower().split())
        for check in checks:
            assert check in stmt, f"{table}: CHECK {check!r} missing"


def test_jsonb_columns_are_never_indexed() -> None:
    """The jsonb config blobs are opaque payloads — never filtered on."""
    jsonb_columns = (
        "auth",
        "callback",
        "timeouts",
        "retry",
        "rate_limit",
        "operations",
        "health",
        "queue",
        "snapshot",
        "changed_fields",
    )
    index_statements = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith(("create index", "create unique index"))
    ]
    for stmt in index_statements:
        lowered = " ".join(stmt.lower().split())
        for column in jsonb_columns:
            assert not re.search(rf"\b{column}\b", lowered), (
                f"jsonb column {column!r} must never be indexed: {stmt}"
            )


def test_hub_system_version_is_append_only() -> None:
    """No migration carries an UPDATE/DELETE/TRUNCATE statement — and none
    targets ``hub_system_version`` (the audit trail is a query on an
    append-only table; the spec's 'prior versions remain readable')."""
    all_sql = " ".join(_statements()).lower()
    assert "update " not in all_sql
    assert "delete " not in all_sql
    assert "truncate" not in all_sql
    # hub_system_version appears only in its CREATE TABLE and index DDL.
    for stmt in _statements():
        lowered = " ".join(stmt.lower().split())
        if "hub_system_version" in lowered:
            assert lowered.startswith(("create table ", "create index")), stmt


def test_soft_delete_column_on_hub_system() -> None:
    """Soft delete (deleted_at) keeps the version FK valid (design §2.1)."""
    stmt = " ".join(_table_statement("hub_system").lower().split())
    assert "deleted_at timestamptz" in stmt
    assert "on delete cascade" not in stmt


def test_foreign_keys_are_plain_references_without_cascade() -> None:
    all_sql = " ".join(_statements()).lower()
    assert "references hub_system (id)" in all_sql
    assert "on delete cascade" not in all_sql


def test_every_index_is_async() -> None:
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


def test_dsql_unsupported_syntax_absent() -> None:
    all_sql = " ".join(_statements()).lower()
    assert "create type" not in all_sql  # enums are text + CHECK
    assert "truncate" not in all_sql
    assert "temporary" not in all_sql
    assert "create extension" not in all_sql


def test_hub_openapi_unique_per_system_version() -> None:
    stmt = " ".join(_table_statement("hub_openapi").lower().split())
    assert "unique (system_id, version)" in stmt


def test_hub_mapping_primary_key_is_id_version() -> None:
    stmt = " ".join(_table_statement("hub_mapping").lower().split())
    assert "primary key (id, version)" in stmt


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
        if sql.strip().lower().startswith(("create ", "insert into hub"))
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
# The hub_system.kind CHECK widening (add-intake-routing-and-agreement, task
# 5.2): the enum gains ``agreement`` via DROP CONSTRAINT + ADD CONSTRAINT …
# NOT VALID + ALTER TABLE ASYNC VALIDATE CONSTRAINT (DSQL cannot alter a CHECK
# in place and has no CREATE TYPE).
# ---------------------------------------------------------------------------


def _hub_system_kind_alter_statements() -> list[str]:
    return [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("alter table") and "hub_system" in stmt.lower()
    ]


def test_kind_check_is_widened_to_include_agreement() -> None:
    """The kind enum migration adds ``agreement`` (the agreement path reads
    TMF651 Agreements at order intake)."""
    add_statements = [
        stmt
        for stmt in _hub_system_kind_alter_statements()
        if "add constraint" in stmt.lower() and "check" in stmt.lower()
    ]
    assert add_statements, "no ADD CONSTRAINT … CHECK migration for hub_system.kind"
    joined = " ".join(" ".join(s.lower().split()) for s in add_statements)
    for kind in ("fulfillment", "billing", "inventory", "party", "cpq", "agreement"):
        assert f"'{kind}'" in joined, f"kind enum migration missing '{kind}'"


def test_kind_check_widening_follows_the_dsql_not_valid_pattern() -> None:
    """DSQL requires CHECK constraints added via ALTER TABLE to be NOT VALID,
    then validated asynchronously — the drop / add-NOT-VALID / async-validate
    triple is present."""
    alters = _hub_system_kind_alter_statements()
    lowered = [" ".join(s.lower().split()) for s in alters]
    assert any("drop constraint" in s for s in lowered), "no DROP CONSTRAINT migration"
    assert any("add constraint" in s and "not valid" in s for s in lowered), (
        "no ADD CONSTRAINT … NOT VALID migration"
    )
    assert any("validate constraint" in s for s in lowered), (
        "no VALIDATE CONSTRAINT migration"
    )


def test_kind_widening_keeps_the_original_enum_values() -> None:
    """The widened CHECK is a superset of the original enum — no existing kind
    value is dropped (backward compatibility)."""
    original = {
        "fulfillment",
        "billing",
        "inventory",
        "party",
        "cpq",
    }
    add_statements = [
        stmt
        for stmt in _hub_system_kind_alter_statements()
        if "add constraint" in stmt.lower() and "check" in stmt.lower()
    ]
    assert add_statements
    import re as _re

    values: set[str] = set()
    for stmt in add_statements:
        match = _re.search(r"kind in \(([^)]*)\)", stmt.lower())
        assert match, "no kind IN (…) CHECK found"
        values.update(
            part.strip().strip("'")
            for part in match.group(1).split(",")
            if part.strip()
        )
    assert original <= values, f"widened enum dropped values: {original - values}"


# ---------------------------------------------------------------------------
# add-appointment-flowback (tasks 2.1–2.3): hub_notification, hub_outbox and
# the hub_mapping.direction CHECK widening.
# ---------------------------------------------------------------------------


def test_hub_notification_schema_guarantees() -> None:
    """Task 2.1: the audit + dedupe table carries the closed outcome/event_type
    CHECKs and the non-null payload_hash (design › Data model › 1)."""
    stmt = " ".join(_table_statement("hub_notification").lower().split())
    assert "check (outcome in ('accepted', 'rejected_mapping'))" in stmt
    assert (
        "check (event_type in ('appointmentcreateevent', "
        "'appointmentstatechangeevent'))" in stmt
    )
    assert (
        "payload_hash    text not null" in stmt or "payload_hash text not null" in stmt
    )
    assert "event_id        uuid" in stmt or "event_id uuid" in stmt


def test_dedupe_unique_index_covers_the_triple() -> None:
    """Task 2.1: the unique key is exactly (system_id, external_ref,
    notification_id) — the dedupe triple (D4)."""
    stmts = [
        " ".join(s.lower().split())
        for s in _statements()
        if s.lower().startswith("create unique index")
    ]
    assert any(
        "hub_notification_dedupe_uq on hub_notification (system_id, external_ref, notification_id)"
        in s
        for s in stmts
    ), stmts


def test_outbox_files_derived_from_outbox_ddl() -> None:
    """Task 2.2: hub_outbox is derived statement-for-statement from
    py-common's OUTBOX_DDL with the table renamed outbox -> hub_outbox (the
    project_outbox / service_catalog_outbox parity pattern), so the event-hub
    sweeper's eligibility query covers it with zero code change."""
    from galaxy_common.events import OUTBOX_DDL

    outbox_statements = [
        _strip_comments(path.read_text(encoding="utf-8"))
        for path in _migration_files()
        if "hub_outbox" in path.name
    ]
    assert len(outbox_statements) == len(OUTBOX_DDL) == 2
    for stmt, ddl in zip(outbox_statements, OUTBOX_DDL, strict=True):
        assert stmt == ddl.replace("outbox", "hub_outbox")


def test_mapping_direction_check_is_widened_to_notification() -> None:
    """Task 2.3: the direction CHECK is widened via the delivered 0013–0015
    drop/recreate/async-validate precedent — one DDL statement per file, the
    widened enum a superset of the original."""
    alters = [
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("alter table") and "hub_mapping" in stmt.lower()
    ]
    lowered = [" ".join(s.lower().split()) for s in alters]
    assert len(alters) == 3, alters
    assert any("drop constraint hub_mapping_direction_check" in s for s in lowered)
    assert any(
        "add constraint ck_hub_mapping_direction" in s
        and "not valid" in s
        and "'notification'" in s
        for s in lowered
    ), lowered
    assert any(
        "alter table async hub_mapping validate constraint ck_hub_mapping_direction"
        in s
        for s in lowered
    ), lowered
    # The widened enum keeps every original value (backward compatibility).
    add = next(s for s in lowered if "add constraint" in s)
    match = re.search(r"direction in \(([^)]*)\)", add)
    assert match
    values = {part.strip().strip("'") for part in match.group(1).split(",")}
    assert {"request", "response", "notification"} == values


def test_mapping_direction_widening_keeps_existing_rows_valid() -> None:
    """Task 2.3 verify: existing ``request``/``response`` rows validate against
    the widened CHECK (the async validation always succeeds) — asserted at the
    DSQL level by the subset property above and exercised through the fake in
    the notifications suite (a ``notification``-direction row inserts)."""
    add = next(
        stmt
        for stmt in _statements()
        if stmt.lower().startswith("alter table")
        and "hub_mapping" in stmt.lower()
        and "add constraint" in stmt.lower()
    )
    match = re.search(r"direction in \(([^)]*)\)", " ".join(add.lower().split()))
    assert match
    values = {part.strip().strip("'") for part in match.group(1).split(",")}
    assert {"request", "response"} <= values
