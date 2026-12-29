"""DSQL data access: connection management, bounded OCC retry, migrations.

Conventions fixed by the ``galaxy-dsql`` skill and AGENTS.md §8.4:

- IAM-auth connections through ``aurora-dsql-python-connector`` (psycopg 3
  flavour); the connector auto-generates and refreshes IAM tokens — this
  module never handles passwords or tokens.
- Whole-transaction retry on serialization conflicts (SQLSTATE ``40001`` /
  DSQL OCC code ``OC000``) with jittered exponential backoff, bounded at 5
  attempts (:func:`transaction`); exhaustion raises :class:`OccExhaustedError`
  (mapped to a TMF 503 by :func:`galaxy_common.tmf.map_exception`).
- Parameterized ``(sql, params)`` only — no string-building path (§8.4).
- Connection cache keyed by ``(host, region, user)`` (TM-07: region is part of
  the key, so two configs differing only by region never share a connection).

SQL composition rules (AGENTS.md §8.4, ADR-0033): every statement that
interpolates identifiers (table names, column lists, ORDER BY terms) MUST be
composed through the helpers below — :func:`select_from`, :func:`count_from`,
:func:`insert_into`, :func:`insert_select_if_absent`, :func:`update_from`,
:func:`delete_from`, :func:`column_list`, :func:`order_by_clause` and
:func:`safe_identifier`. Values are always
``%s``-bound parameters; identifiers are validated against
:data:`SQL_IDENTIFIER_RE` (strict full-string match, fail-closed
``ValueError`` — the rejected value is never echoed into the message);
WHERE/SET fragments are fixed literals joined *inside* the composers and are
rejected when they contain ``;``, ``--`` or ``/*`` (defense in depth). No
f-string/concatenation-built SQL outside this module — the ``tests/repo``
guard enforces it (ADR-0033).

boto3/connector imports are lazy: importing this module needs no AWS
environment.
"""

from __future__ import annotations

import os
import random
import re
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

import psycopg

__all__ = [
    "SQL_IDENTIFIER_RE",
    "DbConfig",
    "DsqlConnectionProvider",
    "Executor",
    "OccExhaustedError",
    "RetryPolicy",
    "column_list",
    "count_from",
    "delete_from",
    "directory_provider_from_env",
    "insert_into",
    "insert_select_if_absent",
    "is_retryable",
    "migrate",
    "order_by_clause",
    "safe_identifier",
    "select_from",
    "transaction",
    "update_from",
]

#: TM-07: module-level connection cache keyed by (host, region, user).
_CONNECTION_CACHE: dict[tuple[str, str, str], Executor] = {}

#: SQLSTATE / DSQL OCC codes that mean "serialization conflict, retry".
_RETRYABLE_SQLSTATES = frozenset({"40001", "OC000"})

_MIGRATION_FILE_RE = re.compile(r"^\d{4}_.+\.sql$")

#: Bookkeeping table for :func:`migrate` (one DDL statement, per DSQL rule 9).
SCHEMA_MIGRATIONS_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    "version text PRIMARY KEY, "
    "applied_at timestamptz NOT NULL DEFAULT now())"
)


@runtime_checkable
class Executor(Protocol):
    """Minimal psycopg-Connection surface the library uses.

    Everything else is a fake's job — unit tests drive :func:`transaction`
    with an in-memory fake, no cluster needed.
    """

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any: ...

    def transaction(self) -> AbstractContextManager[Any]: ...


@dataclass(frozen=True)
class DbConfig:
    """DSQL connection configuration (IAM auth; no credentials here)."""

    host: str
    region: str = "us-east-2"
    user: str = "galaxy"  # DSQL IAM database user
    application_name: str | None = None


class ConnectionProvider(Protocol):
    """Supplies connections to :func:`transaction` (injectable for tests)."""

    def connect(self) -> Executor: ...


class DsqlConnectionProvider:
    """Connection provider backed by the aurora-dsql psycopg connector.

    One cached psycopg connection per ``(host, region, user)`` per warm
    environment, reused across invocations (galaxy-dsql rule 1). The cached
    connection is discarded on :class:`psycopg.OperationalError` (via
    :meth:`invalidate`) so the next :meth:`connect` makes a fresh one.
    """

    def __init__(self, config: DbConfig) -> None:
        self._config = config

    @property
    def cache_key(self) -> tuple[str, str, str]:
        cfg = self._config
        return (cfg.host, cfg.region, cfg.user)

    def connect(self) -> Executor:
        key = self.cache_key
        cached = _CONNECTION_CACHE.get(key)
        if cached is not None:
            return cached
        conn = self._create()
        _CONNECTION_CACHE[key] = conn
        return conn

    def invalidate(self, conn: Executor) -> None:
        """Discard a cached connection (called on OperationalError)."""
        key = self.cache_key
        if _CONNECTION_CACHE.get(key) is conn:
            del _CONNECTION_CACHE[key]

    def _create(self) -> Executor:
        # Lazy import: importing galaxy_common.db must not require the
        # connector's runtime (and any AWS environment) at module load.
        from aurora_dsql_psycopg import connect

        cfg = self._config
        kwargs: dict[str, Any] = {
            "host": cfg.host,
            "region": cfg.region,
            "user": cfg.user,
        }
        if cfg.application_name is not None:
            kwargs["application_name"] = cfg.application_name
        conn: Executor = connect(**kwargs)
        return conn


class OccExhaustedError(Exception):
    """OCC retries exhausted; mapped to a TMF 503 by ``tmf.map_exception``."""

    def __init__(self, attempts: int) -> None:
        self.attempts = attempts
        super().__init__(f"serialization conflicts persisted after {attempts} attempts")


def is_retryable(exc: BaseException) -> bool:
    """True when the exception is a DSQL serialization conflict.

    Detection is **attribute-based** (SQLSTATE ``40001`` or DSQL OCC code
    ``OC000`` on the error's ``sqlstate``/``diag`` attributes) — never message
    strings, so a message that merely mentions a conflict cannot amplify
    retries (threat model D-2).
    """
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate in _RETRYABLE_SQLSTATES:
        return True
    diag = getattr(exc, "diag", None)
    diag_sqlstate = getattr(diag, "sqlstate", None)
    return isinstance(diag_sqlstate, str) and diag_sqlstate in _RETRYABLE_SQLSTATES


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded jittered backoff for whole-transaction OCC retry.

    Defaults per the design (resolves HLD Open Question 1): 5 attempts, base
    50 ms, cap 2 s, full jitter —
    ``delay = uniform(0, min(cap, base * 2**(attempt - 1)))``.
    """

    max_attempts: int = 5
    base_delay_s: float = 0.05
    max_delay_s: float = 2.0


def _retry_policy_from_env() -> RetryPolicy:
    """Retry policy from GALAXY_OCC_* env vars (design Configuration table)."""

    def _int(name: str, default: int) -> int:
        raw = os.environ.get(name)
        try:
            return int(raw) if raw is not None else default
        except ValueError:
            return default

    return RetryPolicy(
        max_attempts=_int("GALAXY_OCC_MAX_ATTEMPTS", 5),
        base_delay_s=_int("GALAXY_OCC_BASE_DELAY_MS", 50) / 1000.0,
        max_delay_s=_int("GALAXY_OCC_MAX_DELAY_MS", 2000) / 1000.0,
    )


def _default_provider() -> DsqlConnectionProvider:
    host = os.environ.get("GALAXY_DSQL_HOST")
    if not host:
        raise RuntimeError("GALAXY_DSQL_HOST is required for default DSQL access")
    return DsqlConnectionProvider(
        DbConfig(
            host=host,
            region=os.environ.get("GALAXY_DSQL_REGION", "us-east-2"),
            user=os.environ.get("GALAXY_DSQL_USER", "galaxy"),
        )
    )


def directory_provider_from_env() -> DsqlConnectionProvider | None:
    """The identity-directory provider from ``GALAXY_DIRECTORY_DSQL_*`` env.

    The identity-access directory tables (``identity_customer_assignment``,
    ``identity_program_assignment``, ``identity_audit_entry``) live on the
    shared Foundation cluster. A component that owns a **dedicated** DSQL
    cluster (board m-2674; ADR-0034) passes this provider to
    :func:`galaxy_common.policy.authorize` as ``directory_provider`` so the
    directory interactions never hit its own cluster.

    Returns ``None`` when ``GALAXY_DIRECTORY_DSQL_HOST`` is unset, so callers
    fall back to the component provider — the default behaviour for every
    shared-cluster component (byte-identical, backward compatible). Same shape
    as the ``GALAXY_DSQL_*`` default-provider factory above.
    """
    host = os.environ.get("GALAXY_DIRECTORY_DSQL_HOST")
    if not host:
        return None
    return DsqlConnectionProvider(
        DbConfig(
            host=host,
            region=os.environ.get("GALAXY_DIRECTORY_DSQL_REGION", "us-east-2"),
            user=os.environ.get("GALAXY_DIRECTORY_DSQL_USER", "galaxy"),
        )
    )


def transaction[T](
    work: Callable[[Executor], T],
    *,
    provider: ConnectionProvider | None = None,
    retry: RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Run ``work(conn)`` inside ``conn.transaction()`` with whole-tx OCC retry.

    - ``provider`` defaults to a lazily built :class:`DsqlConnectionProvider`
      from ``GALAXY_DSQL_*`` env vars (injectable for tests — the fake never
      needs a cluster).
    - Retryable detection: :func:`is_retryable` (SQLSTATE 40001 / DSQL OC000
      on error attributes, never message strings).
    - ``sleep`` is injectable so tests assert the jittered backoff without
      waiting.
    - On exhaustion: raise :class:`OccExhaustedError` (mapped to TMF 503).
    - Non-retryable exceptions propagate unchanged (rollback happens via the
      transaction context manager).
    - On :class:`psycopg.OperationalError` the cached connection is discarded
      so the next attempt gets a fresh one.
    """
    if provider is None:
        provider = _default_provider()
    policy = retry if retry is not None else _retry_policy_from_env()

    attempt = 0
    while True:
        attempt += 1
        conn = provider.connect()
        try:
            with conn.transaction():
                return work(conn)
        except Exception as exc:
            # OCC conflicts (SQLSTATE 40001 / DSQL OC000) are retryable even
            # though psycopg models SerializationFailure as an OperationalError
            # subclass — so retryability is checked FIRST.
            if is_retryable(exc):
                if attempt < policy.max_attempts:
                    ceiling = min(
                        policy.max_delay_s, policy.base_delay_s * 2 ** (attempt - 1)
                    )
                    sleep(random.uniform(0.0, ceiling))
                    continue
                raise OccExhaustedError(attempts=attempt) from exc
            if isinstance(exc, psycopg.OperationalError):
                # Connection loss / query timeout: discard the cached connection
                # so the next attempt gets a fresh one, then propagate (503).
                invalidate = getattr(provider, "invalidate", None)
                if callable(invalidate):
                    invalidate(conn)
                raise
            raise


# --------------------------------------------------------------------------
# Validated SQL composition (AGENTS.md §8.4, ADR-0033)
# --------------------------------------------------------------------------

#: The platform's canonical SQL identifier family — the same pattern as
#: ``events._TABLE_NAME_RE`` and the event-hub sweeper's ``TABLE_NAME_RE``
#: (``^[a-z_][a-z0-9_]*$``). SEC-TM-1 (threat model / board m-1584):
#: validation is pinned to :meth:`re.Pattern.fullmatch` — never
#: ``re.match``/``re.search`` with a ``$`` anchor, because Python's ``$``
#: also matches immediately before a trailing newline (``"…_outbox\n"``
#: would pass). The pattern therefore carries no ``$``; ``fullmatch`` is
#: the strict fail-closed form. Uppercase, dots, spaces, quotes, leading
#: digits, semicolons and every other non-identifier character are rejected.
SQL_IDENTIFIER_RE: Final = re.compile(r"[a-z_][a-z0-9_]*")

#: One ORDER BY term: a bare identifier, or identifier + optional direction.
#: Matched case-insensitively (the design's "case-folded" pattern); the term
#: is emitted **as passed** — byte-identity with the migrated call sites,
#: which pass literals like ``"generated_at DESC"`` (threat-model §5.1 pin).
_ORDER_BY_TERM_RE: Final = re.compile(
    r"[a-z_][a-z0-9_]*( (?:asc|desc))?", re.IGNORECASE
)

#: Substrings rejected in clause fragments (statement terminator and comment
#: openers) — defense in depth on top of the structural guard (§ B semantics 2).
_FRAGMENT_FORBIDDEN: Final = (";", "--", "/*")


def safe_identifier(name: str) -> str:
    """Validated pass-through for a SQL identifier (table or column name).

    Fail closed: raises ``ValueError`` on anything that is not a full match
    of :data:`SQL_IDENTIFIER_RE` — before any SQL text exists. The message
    NEVER echoes the rejected value (a rejected value could be request-derived
    one day; echoing it into logs would be log injection — threat model R-2).
    """
    if SQL_IDENTIFIER_RE.fullmatch(name) is None:
        raise ValueError("invalid SQL identifier (must match SQL_IDENTIFIER_RE)")
    return name


def _validated_fragment(fragment: str) -> str:
    """Reject clause fragments carrying ``;``, ``--`` or ``/*`` (no echo)."""
    if any(forbidden in fragment for forbidden in _FRAGMENT_FORBIDDEN):
        raise ValueError(
            "invalid SQL clause fragment (fragments must not contain ';', '--' or '/*')"
        )
    return fragment


def _join_fragments(fragments: Sequence[str], separator: str) -> str:
    """Join fixed clause fragments inside a statement composer (§ B: no
    standalone fragment helper — joining rides inside the composers)."""
    return separator.join(_validated_fragment(fragment) for fragment in fragments)


def column_list(*columns: str) -> str:
    """Validated column names joined with ``", "`` (``"id, state"``).

    Every column passes :func:`safe_identifier`; a hostile column rejects the
    whole list (fail closed).
    """
    if not columns:
        raise ValueError("column_list requires at least one column")
    return ", ".join(safe_identifier(column) for column in columns)


def order_by_clause(*terms: str) -> str:
    """Validated ORDER BY terms joined with ``", "``.

    Each term is a bare identifier or identifier + optional ``ASC``/``DESC``
    direction (matched case-insensitively; the term is emitted as passed, so
    migrated call sites keep byte-identical SQL text). Anything else —
    ``"1=1"``, ``"created_at; DROP TABLE x"``, a comma within a term — is
    rejected fail-closed at composition time.
    """
    if not terms:
        raise ValueError("order_by_clause requires at least one term")
    for term in terms:
        if _ORDER_BY_TERM_RE.fullmatch(term) is None:
            raise ValueError(
                "invalid ORDER BY term (identifier with optional ASC/DESC)"
            )
    return ", ".join(terms)


def select_from(
    columns: Sequence[str],
    table: str,
    *,
    where: Sequence[str] | None = None,
    order_by: Sequence[str] | None = None,
    limit_offset: bool = False,
) -> str:
    """Compose ``SELECT <columns> FROM <table> [WHERE …] [ORDER BY …]``.

    Identifiers are validated fail-closed; ``where``/``order_by`` are fixed
    clause fragments joined with ``" AND "`` / ``", "`` **inside** the helper
    (no standalone fragment composition — ADR-0033). ``limit_offset=True``
    appends the literal ``" LIMIT %s OFFSET %s"`` — values stay bound.
    """
    sql = f"SELECT {column_list(*columns)} FROM {safe_identifier(table)}"
    if where:
        sql += " WHERE " + _join_fragments(where, " AND ")
    if order_by:
        sql += " ORDER BY " + order_by_clause(*order_by)
    if limit_offset:
        sql += " LIMIT %s OFFSET %s"
    return sql


def count_from(table: str, *, where: Sequence[str] | None = None) -> str:
    """Compose ``SELECT COUNT(*) FROM <table> [WHERE …]``.

    ``COUNT(*)`` is not an identifier — hence its own composer (the
    platform's paging helpers need exactly this shape).
    """
    sql = f"SELECT COUNT(*) FROM {safe_identifier(table)}"
    if where:
        sql += " WHERE " + _join_fragments(where, " AND ")
    return sql


def insert_into(table: str, columns: Sequence[str]) -> str:
    """Compose ``INSERT INTO <table> (<columns>) VALUES (%s, …)``.

    One bound placeholder per column, generated from the column count — no
    caller text reaches the placeholder shape.
    """
    column_names = column_list(*columns)
    placeholders = ", ".join(["%s"] * len(columns))
    return (
        f"INSERT INTO {safe_identifier(table)} ({column_names}) VALUES ({placeholders})"
    )


def update_from(
    table: str,
    *,
    set_fragments: Sequence[str],
    where: Sequence[str] | None = None,
) -> str:
    """Compose ``UPDATE <table> SET <fragments> [WHERE …]``.

    The shared outbox mark is exactly
    ``update_from(table, set_fragments=("published_at = now()",),
    where=("id = %s", "published_at IS NULL"))``.
    """
    if not set_fragments:
        raise ValueError("update_from requires at least one SET fragment")
    sets = _join_fragments(set_fragments, ", ")
    sql = f"UPDATE {safe_identifier(table)} SET {sets}"
    if where:
        sql += " WHERE " + _join_fragments(where, " AND ")
    return sql


def delete_from(table: str, *, where: Sequence[str] | None = None) -> str:
    """Compose ``DELETE FROM <table> [WHERE …]``.

    Identifiers are validated fail-closed via :func:`safe_identifier`;
    ``where`` fragments are fixed clause fragments joined with ``" AND "``
    inside the helper. An omitted or empty ``where`` emits the unbounded
    ``DELETE FROM <table>``.
    """
    sql = f"DELETE FROM {safe_identifier(table)}"
    if where:
        sql += " WHERE " + _join_fragments(where, " AND ")
    return sql


def insert_select_if_absent(
    table: str, columns: Sequence[str], *, fold_sql: str
) -> str:
    """Compose ``INSERT INTO <table> (<columns>) SELECT %s, … WHERE NOT
    EXISTS (<fold_sql>)``.

    One bound placeholder per column, generated from the column count (no
    caller text reaches the placeholder shape). The table and columns pass
    :func:`safe_identifier` / :func:`column_list`; ``fold_sql`` is validated
    as a clause fragment (``;``/``--``/``/*`` rejected fail-closed). The
    rejected value is never echoed into the message.
    """
    if not fold_sql:
        raise ValueError("insert_select_if_absent requires a non-empty fold_sql")
    column_names = column_list(*columns)
    placeholders = ", ".join(["%s"] * len(columns))
    fold = _validated_fragment(fold_sql)
    return (
        f"INSERT INTO {safe_identifier(table)} ({column_names}) "
        f"SELECT {placeholders} WHERE NOT EXISTS ({fold})"
    )


# --------------------------------------------------------------------------
# Migration runner
# --------------------------------------------------------------------------


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    """Normalize an execute() result to rows (psycopg cursor or fake)."""
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        rows = fetchall()
        return [tuple(row) for row in rows]
    if result is None:
        return []
    # A bare list/tuple of rows (no cursor): normalise each row, never wrap the
    # whole list as a single row (review-code-6).
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def migrate(
    conn: Executor,
    migrations_dir: str | Path,
    *,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval_s: float = 1.0,
) -> list[str]:
    """Apply versioned ``NNNN_<name>.sql`` migrations (one DDL per file).

    Bookkeeping lives in ``schema_migrations(version, applied_at)``. Each
    statement is committed in its **own** transaction via ``conn.transaction()``
    — the connector defaults to ``autocommit=False`` (psycopg3 autobegins), so
    without an explicit transaction the DDL would never commit against a real
    DSQL connection (review-code-2). This also honours DSQL rule 9: one DDL per
    transaction, never mixing DDL and DML (the ``schema_migrations`` insert is
    DML and runs in its own transaction). ``CREATE INDEX ASYNC`` statements
    return a ``job_id`` which is waited on with the DSQL ``sys.wait_for_job``
    procedure before returning, so callers never see a half-built index.

    Already-applied versions are skipped (idempotent re-run). Returns the list
    of versions applied by this call (empty when up to date).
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
        if _is_async_index_ddl(sql):
            _wait_for_index_jobs(conn, rows, sleep, poll_interval_s)
        with conn.transaction():
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
            )
        applied_now.append(version)
    return applied_now


def _strip_sql_comments(sql: str) -> str:
    """Remove ``--`` comment lines (migration files document themselves)."""
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return "\n".join(lines).strip()


def _is_async_index_ddl(sql: str) -> bool:
    # Comment-aware: migration files carry ``--`` documentation lines, and the
    # statement detection must not be defeated by them (add-identity-access).
    stripped = _strip_sql_comments(sql).lstrip("(").lower()
    return stripped.startswith(("create index async", "create unique index async"))


def _wait_for_index_jobs(
    conn: Executor,
    rows: list[tuple[Any, ...]],
    sleep: Callable[[float], None],
    poll_interval_s: float,
    max_wait_s: float = 300.0,
) -> None:
    """Wait for CREATE INDEX ASYNC jobs to finish (DSQL ``sys.wait_for_job``).

    ``CREATE INDEX ASYNC`` returns a ``job_id``; the documented way to block
    until the index is active is ``sys.wait_for_job(job_id)``. When the
    statement returned no job id (e.g. a fake), fall back to polling
    ``sys.jobs`` for in-progress jobs, bounded by ``max_wait_s`` so a stuck
    job can never hang the migration forever.
    """
    job_ids = [str(row[0]) for row in rows if row and row[0] is not None]
    if job_ids:
        for job_id in job_ids:
            conn.execute("SELECT sys.wait_for_job(%s)", (job_id,))
        return
    # No job id available: poll sys.jobs until no job is in progress (bounded).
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
