"""Migration tests for the model-registry tables (task 2.1).

Layers, per the task's verify criteria:

1. **SQL-parse checks** — every migration file is one DSQL-conformant DDL
   statement (``text`` + ``CHECK`` enums, no ``CREATE TYPE``, ``CREATE INDEX
   ASYNC``, jsonb never indexed, no interpolation);
2. **Idempotent application** — ``galaxy_common.db.migrate`` applies all
   migrations through the scripted ``FakeExecutor`` exactly once, waits for
   the async index jobs, and a re-run applies nothing;
3. **The ``model_registry_outbox`` parity** — the ``outbox/`` files are derived
   from py-common's ``OUTBOX_DDL`` (table renamed per D9), statement for
   statement (the ``party_account_outbox`` precedent).
"""

from __future__ import annotations

import re
from pathlib import Path

from galaxy_common.db import migrate
from galaxy_common.events import OUTBOX_DDL
from galaxy_common.testing import FakeExecutor

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"

#: The three ``model_registry_``-prefixed tables the design's data model
#: defines (design §2); the fourth (``model_registry_outbox``) lives in
#: ``outbox/``.
EXPECTED_TABLES = {
    "model_registry_profile",
    "model_registry_binding",
    "model_registry_audit",
}

#: The five async index statements in ``migrations/`` (design §2).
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


def test_all_design_tables_are_created() -> None:
    created: set[str] = set()
    for stmt in _statements():
        if stmt.lower().startswith("create table "):
            name = stmt.split("(", 1)[0].split()[2].strip()
            created.add(name)
    assert created == EXPECTED_TABLES


def test_natural_key_unique_constraints() -> None:
    """UNIQUE(name) on the profile, UNIQUE(agent) on the binding (design §2,
    D4 — the functional no-duplicate guarantee)."""
    profile = next(
        s
        for s in _statements()
        if s.lower().startswith("create table model_registry_profile ")
    )
    assert "UNIQUE (name)" in profile
    assert "uq_model_registry_profile_name" in profile
    binding = next(
        s
        for s in _statements()
        if s.lower().startswith("create table model_registry_binding ")
    )
    assert "UNIQUE (agent)" in binding
    assert "uq_model_registry_binding_agent" in binding


def test_profile_check_constraints_cover_the_closed_enums() -> None:
    """The authType/state enums are closed (contract › ModelProfile) and the
    timeout/max-tokens CHECKs reject non-positive values (design §2)."""
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table model_registry_profile ")
    )
    assert "'apiKey'" in stmt and "'oauth2ClientCredentials'" in stmt
    assert "'active'" in stmt and "'inactive'" in stmt
    assert "timeout_seconds > 0" in stmt
    assert "max_tokens > 0" in stmt
    assert "secret_reference      text NOT NULL" in stmt


def test_audit_check_constraints_cover_the_closed_enums() -> None:
    stmt = next(
        s
        for s in _statements()
        if s.lower().startswith("create table model_registry_audit ")
    )
    assert "'user'" in stmt and "'client'" in stmt
    assert "'modelProfile'" in stmt and "'agentModelBinding'" in stmt


def test_jsonb_columns_are_never_indexed() -> None:
    """DSQL rule 5: jsonb columns are not indexable (design §2 — the audit
    ``changed_fields`` is opaque and never filtered or sorted on)."""
    for stmt in _statements():
        if stmt.lower().startswith("create index async"):
            assert "jsonb" not in stmt.lower()
            assert "changed_fields" not in stmt.lower()


def test_the_five_async_indexes_exist() -> None:
    indexes = [s for s in _statements() if s.lower().startswith("create index async")]
    assert len(indexes) == EXPECTED_ASYNC_INDEXES
    indexed = " ".join(" ".join(indexes).lower().split())
    for column in (
        "model_registry_profile (state)",
        "model_registry_profile (provider)",
        "model_registry_binding (profile_name)",
        "model_registry_audit (created_at)",
        "model_registry_audit (target_type, target_id)",
    ):
        assert column in indexed, f"missing async index on {column}"


# --------------------------------------------------------------------------
# 2. Idempotent application through the migration runner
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
# 3. model_registry_outbox parity with py-common's OUTBOX_DDL (task 2.1)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement with
    the table renamed ``outbox`` → ``model_registry_outbox`` — statement for
    statement, so the custom resource's bundled copy stays faithful to
    py-common's contract (the ``party_account_outbox`` precedent)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "model_registry_outbox")
        assert body == expected, f"{path.name} drifted from OUTBOX_DDL"


def test_outbox_parity_test_fails_when_a_statement_is_altered() -> None:
    """The parity test is a real guard: altering one derived statement makes
    the comparison fail (task 2.1 verify)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    ddl = OUTBOX_DDL[0]
    altered = ddl.replace(
        "published_at timestamptz", "published_at timestamptz NOT NULL"
    )
    expected = altered.replace("outbox", "model_registry_outbox")
    body = _strip_comments(files[0].read_text(encoding="utf-8"))
    assert body != expected, "the parity comparison must detect an altered statement"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"
