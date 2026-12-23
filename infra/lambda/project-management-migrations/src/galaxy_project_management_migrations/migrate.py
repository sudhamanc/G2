"""DSQL migration runner (add-project-management-core task 7.2 — the product-ordering pattern).

Applies the versioned ``NNNN_<name>.sql`` migrations bundled at
``galaxy_project_management_migrations/sql/`` — byte-identical copies of
``services/project-management/migrations/`` + ``services/project-management/outbox/``
(a unit test proves the parity, so the two can never drift silently) — to the
shared DSQL cluster. The project-management stack has no seed custom resource
(no role rows to insert), so this runner is the stack's only DDL path:
fresh cluster → migrations → the API/consumer Lambdas run against the tables.

Self-contained on purpose: the semantics mirror ``galaxy_common.db.migrate``
(one DDL statement per transaction — DSQL rule 9; ``schema_migrations``
bookkeeping; ``CREATE INDEX ASYNC`` jobs waited on via ``sys.wait_for_job``)
without importing py-common, so the deploy path never rides on a library that
other changes edit concurrently.

Idempotent: already-applied versions are skipped, so re-deploys are no-ops and
the deploy runbook's "re-deploy reports no changes" gate holds. There is no
OCC retry here: at deploy time this custom resource is the only writer of
``schema_migrations`` and of the ``project_*`` DDL, so a serialization
conflict means a concurrent manual change — the custom resource fails,
CloudFormation rolls back, and the operator re-deploys (already-applied
versions are skipped, so the retry resumes where it stopped).

**Interrupted-run recovery (2026-12-23 deploy):** the ledger is written *after*
the DDL commits, so a run killed between the two (e.g. a Lambda timeout while
waiting on an async index job whose job has since completed) leaves the object
in place but the version unrecorded — a plain retry would then fail with
``DuplicateTable``. For ``CREATE [UNIQUE] INDEX ASYNC`` migrations the runner
therefore recognises the already-exists error, verifies the index really exists
in ``pg_indexes``, and records the version as applied instead of failing. Any
other error (or a missing index) is re-raised unchanged.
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

#: Index name inside a ``CREATE [UNIQUE] INDEX [CONCURRENTLY] [ASYNC]
#: [IF NOT EXISTS] <name>`` statement (comment-stripped SQL).
_INDEX_NAME_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:ASYNC\s+)?"
    r"(?:IF\s+NOT\s+EXISTS\s+)?\"?([A-Za-z_][A-Za-z0-9_$]*)\"?",
    re.IGNORECASE,
)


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

    Each statement commits in its **own** transaction via ``conn.transaction()``.
    The handler opens the connection with ``autocommit=True`` (DSQL does not
    support SAVEPOINT; under the connector's default ``autocommit=False`` a
    nested ``transaction()`` would issue a SAVEPOINT that DSQL rejects — see
    ``handler._connect``), so each explicit ``transaction()`` block becomes a
    real BEGIN/COMMIT. This honours DSQL rule 9: one DDL per transaction, never
    mixing DDL and DML (the ``schema_migrations`` insert is DML and runs in its
    own transaction). Async DDL (``CREATE [UNIQUE] INDEX ASYNC`` and
    ``ALTER TABLE ASYNC … VALIDATE CONSTRAINT``) returns a ``job_id`` which is
    waited on with the DSQL ``sys.wait_for_job`` procedure before returning,
    so callers never see a half-built index or an unvalidated constraint.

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
            if not _is_create_index_async(sql) or not _already_exists(exc):
                raise
            # Interrupted-run recovery: a previous run committed the async
            # index job but was killed before the ledger write (e.g. a Lambda
            # timeout). Verify the index really exists, then record the
            # version instead of failing the deploy on a duplicate object.
            if not _index_exists(conn, _index_name_of(sql)):
                raise
            with conn.transaction():
                conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
                )
            applied_now.append(version)
            continue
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


def _is_create_index_async(sql: str) -> bool:
    """True for the ``CREATE [UNIQUE] INDEX … ASYNC`` form (index-returning job)."""
    stripped = _strip_sql_comments(sql).lstrip("(").lower()
    return stripped.startswith(("create index async", "create unique index async"))


def _index_name_of(sql: str) -> str:
    """The index name a ``CREATE … INDEX`` statement creates ("" if unparseable)."""
    match = _INDEX_NAME_RE.search(_strip_sql_comments(sql))
    return match.group(1) if match else ""


def _already_exists(exc: BaseException) -> bool:
    """True when a psycopg/DSQL error says the object already exists.

    Duck-typed on purpose (the runner never imports psycopg): the PostgreSQL
    ``duplicate_table`` SQLSTATE (42P07, which ``psycopg.errors.DuplicateTable``
    carries) or an "already exists" message. The caller still verifies the
    object's existence before treating the migration as applied, so a false
    positive here can never mask a real failure.
    """
    if getattr(exc, "sqlstate", None) == "42P07":
        return True
    return "already exists" in str(exc).lower()


def _index_exists(conn: MigrationConnection, index_name: str) -> bool:
    """True when ``pg_indexes`` lists the index in the current schema.

    Parameterized, read-only. The ``schemaname = current_schema()`` guard
    (RC-5) stops a same-named index in another schema from satisfying the
    interrupted-run recovery check. The migration bundle is the only DDL writer
    and index names are unique per schema, so this is belt-and-braces today —
    but the py-common port runs against every component's schema, so the check
    is scoped deliberately.
    """
    if not index_name:
        return False
    rows = _rows_of(
        conn.execute(
            "SELECT indexname FROM pg_indexes"
            " WHERE indexname = %s AND schemaname = current_schema()",
            (index_name,),
        )
    )
    return bool(rows)


def _is_async_ddl(sql: str) -> bool:
    """True when the statement is a DSQL **async** job-returning DDL form.

    Two shapes return a ``job_id`` that must be waited on before the version
    is recorded (RC-IA-4 — the delivered integration-hub runner precedent):
    ``CREATE [UNIQUE] INDEX ASYNC`` and ``ALTER TABLE ASYNC <name> VALIDATE
    CONSTRAINT`` (the async validation of a ``NOT VALID`` CHECK — e.g. the
    project_appointment ``source`` enum widened by add-appointment-flowback
    migration 0117). A synchronous ``ALTER TABLE … ADD CONSTRAINT … NOT VALID``
    is NOT async (the ``ASYNC`` keyword is absent) and does not match.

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
    ``sys.wait_for_job(job_id)`` (RC-IA-4 — the validate job is waited on
    too, so a failing validation fails the migration instead of being
    recorded as applied). When the statement returned no job id (e.g. a
    fake), fall back to polling ``sys.jobs`` for in-progress jobs, bounded by
    ``max_wait_s`` so a stuck job can never hang the migration forever.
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
    raise RuntimeError(f"async index jobs still in progress after {max_wait_s}s")
