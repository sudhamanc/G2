"""DSQL migration runner (add-service-catalog task 6.1 — the event-hub pattern).

Applies the versioned ``NNNN_<name>.sql`` migrations bundled at
``galaxy_service_catalog_migrations/sql/`` — byte-identical copies of
``services/service-catalog/migrations/`` + ``services/service-catalog/outbox/``
(a unit test proves the parity, so the two can never drift silently) — to the
shared DSQL cluster. The service-catalog seed custom resource inserts the
``serviceDesigner`` role row but creates no tables, so this runner is wired
into the service-catalog stack **before** the seed (CloudFormation dependency):
fresh cluster → migrations → seed.

Self-contained on purpose: the semantics mirror ``galaxy_common.db.migrate``
(one DDL statement per transaction — DSQL rule 9; ``schema_migrations``
bookkeeping; async DDL jobs waited on via ``sys.wait_for_job``)
without importing py-common, so the deploy path never rides on a library that
other changes edit concurrently.

Idempotent: already-applied versions are skipped, so re-deploys are no-ops and
the deploy runbook's "re-deploy reports no changes" gate holds. There is no
OCC retry here: at deploy time this custom resource is the only writer of
``schema_migrations`` and of the ``identity_*`` DDL, so a serialization
conflict means a concurrent manual change — the custom resource fails,
CloudFormation rolls back, and the operator re-deploys (already-applied
versions are skipped, so the retry resumes where it stopped).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol

__all__ = [
    "SCHEMA_MIGRATIONS_DDL",
    "MigrationConnection",
    "_created_object_exists",
    "_is_duplicate_object_error",
    "run_migrations",
]

#: Bookkeeping table (one DDL statement, per DSQL rule 9). Mirrors
#: ``galaxy_common.db.SCHEMA_MIGRATIONS_DDL`` so both runners share one ledger.
SCHEMA_MIGRATIONS_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    "version text PRIMARY KEY, "
    "applied_at timestamptz NOT NULL DEFAULT now())"
)

#: Migration file names: ``NNNN_<name>.sql`` (one DDL statement per file).
_MIGRATION_FILE_RE = re.compile(r"^\d{4}_.+\.sql$")


class MigrationConnection(Protocol):
    """Minimal psycopg-Connection surface the runner uses (fakes drive tests)."""

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any: ...

    def transaction(self) -> AbstractContextManager[Any]: ...


def run_migrations(
    conn: MigrationConnection,
    migrations_dir: str | Path,
    *,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval_s: float = 1.0,
    max_wait_s: float = 300.0,
) -> list[str]:
    """Apply unapplied ``NNNN_<name>.sql`` migrations; return the versions applied.

    Each statement commits in its **own** transaction via ``conn.transaction()``
    (the connector defaults to ``autocommit=False`` — psycopg3 autobegins — so
    without an explicit transaction the DDL would never commit against a real
    DSQL connection). This also honours DSQL rule 9: one DDL per transaction,
    never mixing DDL and DML (the ``schema_migrations`` insert is DML and runs
    in its own transaction). Async DDL (``CREATE [UNIQUE] INDEX ASYNC`` and
    ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT``) returns a ``job_id`` which is
    waited on with the DSQL ``sys.wait_for_job`` procedure before returning,
    so callers never see a half-built index or an unvalidated constraint
    (task 1.2 — the swap-style migrations depend on validated constraints).

    Already-applied versions are skipped (idempotent re-run). An empty list
    means the schema is up to date.
    """
    with conn.transaction():
        conn.execute(SCHEMA_MIGRATIONS_DDL)
    applied = {
        str(row[0])
        for row in _rows_of(conn.execute("SELECT version FROM schema_migrations"))
    }

    directory = Path(migrations_dir)
    applied_now: list[str] = []
    for path in sorted(directory.glob("*.sql")):
        if not _MIGRATION_FILE_RE.match(path.name):
            continue
        version = path.stem
        if version in applied:
            continue
        sql = path.read_text(encoding="utf-8")
        try:
            with conn.transaction():
                result = conn.execute(sql)
                rows = _rows_of(result)
        except Exception as exc:
            if _is_duplicate_object_error(exc) and _created_object_exists(conn, sql):
                # Resume safety (deploy-3 finding, 2026-12-21): a previous
                # partial run COMMITTED this statement — the async index job
                # created the index (or the constraint was added) — but died
                # before the version was recorded (e.g. a Lambda timeout
                # inside the async job wait window). The migration's effect
                # is already achieved; record the version and continue
                # instead of failing every retry with DuplicateTable.
                with conn.transaction():
                    conn.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s)",
                        (version,),
                    )
                applied_now.append(version)
                continue
            raise
        if _is_async_ddl(sql):
            _wait_for_async_jobs(
                conn,
                rows,
                sleep=sleep,
                poll_interval_s=poll_interval_s,
                max_wait_s=max_wait_s,
            )
        with conn.transaction():
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
            )
        applied_now.append(version)
    return applied_now


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    """Normalize an execute() result to rows (psycopg cursor or fake)."""
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        # A real psycopg cursor that ran a statement producing no result set
        # (DDL such as CREATE TABLE) raises ProgrammingError on fetchall();
        # its description is None in that case. CREATE INDEX ASYNC does set a
        # description (the job_id column), so its rows are still returned.
        # The in-memory fake has no description attribute and always fetches.
        if hasattr(result, "description") and result.description is None:
            return []
        rows = fetchall()
        return [tuple(row) for row in rows]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _strip_sql_comments(sql: str) -> str:
    """Remove ``--`` comment lines (migration files document themselves)."""
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return "\n".join(lines).strip()


#: PostgreSQL SQLSTATEs for "the object already exists" (psycopg maps them to
#: DuplicateTable / DuplicateObject / DuplicateColumn).
_DUPLICATE_OBJECT_SQLSTATES = frozenset(
    {"42P07", "42710", "42701"}  # duplicate_table / duplicate_object / duplicate_column
)

_CREATE_INDEX_RE = re.compile(
    r"(?is)^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:ASYNC\s+)?(\w+)\s+ON\s+(\w+)"
)
_ADD_CONSTRAINT_RE = re.compile(
    r"(?is)^\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(\w+)\s+ADD\s+CONSTRAINT\s+(\w+)"
)


def _is_duplicate_object_error(exc: BaseException) -> bool:
    """True when the exception is a 'the object already exists' database
    error (psycopg exposes the SQLSTATE as ``sqlstate``; the type name is the
    fallback for fakes and other drivers)."""
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate in _DUPLICATE_OBJECT_SQLSTATES:
        return True
    return type(exc).__name__ in (
        "DuplicateTable",
        "DuplicateObject",
        "DuplicateColumn",
    )


def _created_object_exists(conn: MigrationConnection, sql: str) -> bool:
    """True when the object the statement would create already exists — the
    proof that a previous partial run committed it (the resume-safety check
    behind :func:`run_migrations`' DuplicateTable branch).

    Covers the two DDL shapes the catalog migrations use:
    ``CREATE [UNIQUE] INDEX <name> ON <table>`` (checked against
    ``pg_indexes``) and ``ALTER TABLE <table> ADD CONSTRAINT <name>``
    (checked against ``pg_constraint``). Any other statement shape returns
    False — the exception is re-raised untouched.
    """
    stripped = _strip_sql_comments(sql)
    match = _CREATE_INDEX_RE.match(stripped)
    if match:
        index_name = match.group(1)
        rows = _rows_of(
            conn.execute(
                "SELECT indexname FROM pg_indexes WHERE indexname = %s",
                (index_name,),
            )
        )
        return bool(rows)
    match = _ADD_CONSTRAINT_RE.match(stripped)
    if match:
        table_name, constraint_name = match.group(1), match.group(2)
        rows = _rows_of(
            conn.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conname = %s AND conrelid = %s::regclass",
                (constraint_name, table_name),
            )
        )
        return bool(rows)
    return False


def _is_async_ddl(sql: str) -> bool:
    """True when the statement is a DSQL **async** job-returning DDL form.

    Two shapes return a ``job_id`` that must be waited on before the version
    is recorded (task 1.2, mirroring the integration-hub RC-IA-4 fix):
    ``CREATE [UNIQUE] INDEX ASYNC`` and ``ALTER TABLE ASYNC <name> VALIDATE
    CONSTRAINT`` (the async validation of a ``NOT VALID`` CHECK — e.g. the
    catalog's ``ck_sc_spec_environment`` / ``ck_sc_spec_valid_window`` /
    ``ck_sc_rule_environment``). A synchronous ``ALTER TABLE … ADD CONSTRAINT
    … NOT VALID`` is NOT async (the ``ASYNC`` keyword is absent) and does not
    match.

    Comment-aware: migration files carry ``--`` documentation lines, and the
    statement detection must not be defeated by them.
    """
    stripped = _strip_sql_comments(sql).lstrip("(").lower()
    return stripped.startswith(
        ("create index async", "create unique index async", "alter table async")
    )


def _wait_for_async_jobs(
    conn: MigrationConnection,
    rows: list[tuple[Any, ...]],
    *,
    sleep: Callable[[float], None],
    poll_interval_s: float,
    max_wait_s: float = 300.0,
) -> None:
    """Wait for async DDL jobs to finish (DSQL ``sys.wait_for_job``).

    ``CREATE [UNIQUE] INDEX ASYNC`` and ``ALTER TABLE ASYNC … VALIDATE
    CONSTRAINT`` return a ``job_id``; the documented way to block until the
    job is done (index active / constraint validated) is
    ``sys.wait_for_job(job_id)`` — the validate job is waited on too, so a
    failing validation fails the migration instead of being recorded as
    applied. When the statement returned no job id (e.g. a fake), fall back
    to polling ``sys.jobs`` for in-progress jobs, bounded by ``max_wait_s``
    so a stuck job can never hang the migration forever.
    """
    job_ids = [str(row[0]) for row in rows if row and row[0] is not None]
    if job_ids:
        for job_id in job_ids:
            # ``sys.wait_for_job`` is a procedure, so it is called with CALL
            # (not SELECT), and DSQL does not allow CALL inside a transaction
            # block — it runs in autocommit mode (no transaction wrapper).
            conn.execute("CALL sys.wait_for_job(%s)", (job_id,))
        return
    waited = 0.0
    while waited < max_wait_s:
        rows = _rows_of(
            conn.execute(
                "SELECT job_id FROM sys.jobs WHERE status IN ('submitted', 'processing')"
            )
        )
        if not rows:
            return
        sleep(poll_interval_s)
        waited += poll_interval_s
    raise RuntimeError(f"async DDL jobs still in progress after {max_wait_s}s")
