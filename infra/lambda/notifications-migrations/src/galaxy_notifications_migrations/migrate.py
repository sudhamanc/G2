"""DSQL migration runner (add-notification-service task 8.1 — the project-management pattern).

Applies the versioned ``NNNN_<name>.sql`` migrations bundled at
``galaxy_notifications_migrations/sql/`` — byte-identical copies of
``services/notifications/migrations/`` (a unit test proves the parity, so the
two can never drift silently) — to the component's DEDICATED DSQL cluster
(design › Stack layout: the component stack owns DSQL). The runner is the
stack's DDL path: fresh cluster → migrations → the role bootstrap in the
handler → the API/consumer/sweep/command-consumer/seed Lambdas run against
the tables as the custom ``galaxy`` role.

Self-contained on purpose: the semantics mirror ``galaxy_common.db.migrate``
(one DDL statement per transaction — DSQL rule 9; ``schema_migrations``
bookkeeping; ``CREATE INDEX ASYNC`` jobs waited on via ``sys.wait_for_job``)
without importing py-common, so the deploy path never rides on a library that
other changes edit concurrently.

Idempotent: already-applied versions are skipped, so re-deploys are no-ops and
the deploy runbook's "re-deploy reports no changes" gate holds. There is no
OCC retry here: at deploy time this custom resource is the only writer of
``schema_migrations`` and of the ``notification_*`` DDL, so a serialization
conflict means a concurrent manual change — the custom resource fails,
CloudFormation rolls back, and the operator re-deploys (already-applied
versions are skipped, so the retry resumes where it stopped).
"""

from __future__ import annotations

import random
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
        with conn.transaction():
            result = conn.execute(sql)
            rows = _rows_of(result)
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
            _call_wait_for_job(conn, job_id, sleep=sleep)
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


#: Bounded jittered OCC retry for the idempotent ``sys.wait_for_job`` wait
#: (galaxy-dsql rule 2 — whole-transaction retry on serialization conflicts).
#: The async job mutates ``sys.jobs`` concurrently while ``wait_for_job`` reads
#: it, so the wait's read can hit a *transient* serialization conflict — DSQL
#: ``OC002`` "system setting has changed" (observed on the notifications
#: deploy) or ``OC000`` — which psycopg raises as
#: :class:`psycopg.errors.SerializationFailure` (SQLSTATE ``40001``). Retrying
#: the wait is safe: it only blocks until the job finishes, and the job id is
#: already committed. A deterministic error still surfaces after the bound.
_WAIT_MAX_ATTEMPTS = 6
_WAIT_BASE_DELAY_S = 0.5
_WAIT_MAX_DELAY_S = 8.0


def _call_wait_for_job(
    conn: MigrationConnection,
    job_id: str,
    *,
    sleep: Callable[[float], None],
) -> None:
    """``CALL sys.wait_for_job(job_id)`` with bounded jittered OCC retry.

    ``sys.wait_for_job`` is a procedure, so it is called with CALL (not
    SELECT), and DSQL does not allow CALL inside a transaction block — it runs
    in autocommit mode (no transaction wrapper). A transient serialization
    conflict (``OC000``/``OC002``, SQLSTATE ``40001``) is retried with jittered
    exponential backoff; anything else (and exhaustion of the bound) re-raises.
    """
    from psycopg import errors as pg_errors

    delay = _WAIT_BASE_DELAY_S
    for attempt in range(1, _WAIT_MAX_ATTEMPTS + 1):
        try:
            conn.execute("CALL sys.wait_for_job(%s)", (job_id,))
            return
        except pg_errors.SerializationFailure:
            if attempt >= _WAIT_MAX_ATTEMPTS:
                raise
            # Jittered exponential backoff (galaxy-dsql rule 2).
            sleep(delay + random.random() * delay * 0.25)
            delay = min(delay * 2, _WAIT_MAX_DELAY_S)
