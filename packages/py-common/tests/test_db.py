"""Unit tests for galaxy_common.db (tasks 4.1–4.3).

No live cluster: connections come from fakes or a monkeypatched connector;
OCC conflicts are fabricated errors carrying the documented attribute shapes.
"""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import psycopg
import psycopg.errors
import pytest
from fakes import FakeExecutor, FakeProvider

from galaxy_common import db
from galaxy_common.db import (
    DbConfig,
    DsqlConnectionProvider,
    OccExhaustedError,
    RetryPolicy,
    is_retryable,
    migrate,
    transaction,
)


class _SqlStateError(Exception):
    """Fabricated error carrying a sqlstate attribute (DSQL OC000 shape)."""

    def __init__(self, sqlstate: str) -> None:
        self.sqlstate = sqlstate
        super().__init__(f"fabricated {sqlstate}")


# --------------------------------------------------------------------------
# 4.1 — connection layer
# --------------------------------------------------------------------------


def test_connection_cache_keyed_by_host_region_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TM-07: two configs differing only by region never share a connection."""
    import aurora_dsql_psycopg

    created: list[dict[str, Any]] = []

    def fake_connect(**kwargs: Any) -> FakeExecutor:
        created.append(kwargs)
        return FakeExecutor()

    monkeypatch.setattr(aurora_dsql_psycopg, "connect", fake_connect)
    db._CONNECTION_CACHE.clear()
    try:
        east = DsqlConnectionProvider(
            DbConfig(host="h.example.com", region="us-east-2")
        )
        west = DsqlConnectionProvider(
            DbConfig(host="h.example.com", region="us-west-2")
        )

        conn_east = east.connect()
        conn_west = west.connect()
        assert conn_east is not conn_west
        assert len(created) == 2
        assert created[0]["region"] == "us-east-2"
        assert created[1]["region"] == "us-west-2"

        # Same (host, region, user) reuses the cached connection.
        again = DsqlConnectionProvider(
            DbConfig(host="h.example.com", region="us-east-2")
        )
        assert again.connect() is conn_east
        assert len(created) == 2
    finally:
        db._CONNECTION_CACHE.clear()


def test_operational_error_discards_cached_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fabricated OperationalError discards the cached connection."""
    import aurora_dsql_psycopg

    created: list[FakeExecutor] = []

    def fake_connect(**kwargs: Any) -> FakeExecutor:
        conn = FakeExecutor()
        created.append(conn)
        return conn

    monkeypatch.setattr(aurora_dsql_psycopg, "connect", fake_connect)
    db._CONNECTION_CACHE.clear()
    try:
        provider = DsqlConnectionProvider(DbConfig(host="h.example.com"))
        conn = provider.connect()
        assert provider.cache_key in db._CONNECTION_CACHE

        # transaction() discards the cached connection on OperationalError.
        def work(_conn: Any) -> None:
            raise psycopg.OperationalError("connection lost")

        with pytest.raises(psycopg.OperationalError):
            transaction(work, provider=provider, retry=RetryPolicy())

        assert provider.cache_key not in db._CONNECTION_CACHE

        # The next connect makes a fresh connection.
        fresh = provider.connect()
        assert fresh is not conn
        assert len(created) == 2
    finally:
        db._CONNECTION_CACHE.clear()


# --------------------------------------------------------------------------
# 4.2 — OCC retry
# --------------------------------------------------------------------------


def test_transient_conflict_retried() -> None:
    """First attempt conflicts, second succeeds; one jittered sleep between."""
    conn = FakeExecutor()
    provider = FakeProvider(conn)
    sleeps: list[float] = []
    attempts = {"n": 0}

    def work(_conn: Any) -> str:
        attempts["n"] += 1
        _conn.execute(
            "UPDATE sample_order SET state = %s WHERE id = %s", ("processing", "1")
        )
        if attempts["n"] == 1:
            raise psycopg.errors.SerializationFailure("serialization conflict")
        return "done"

    result = transaction(
        work, provider=provider, retry=RetryPolicy(), sleep=sleeps.append
    )

    assert result == "done"
    assert attempts["n"] == 2
    assert len(sleeps) == 1
    # Full jitter: 0 <= delay <= min(cap, base * 2**(attempt-1)).
    assert 0.0 <= sleeps[0] <= min(2.0, 0.05 * 2**0)
    # The successful attempt's statements are committed.
    assert any("UPDATE sample_order" in sql for sql, _ in conn.committed)


def test_persistent_conflict_503_after_bound() -> None:
    """Every attempt conflicts -> OccExhaustedError with jittered, bounded delays."""
    conn = FakeExecutor()
    provider = FakeProvider(conn)
    sleeps: list[float] = []
    policy = RetryPolicy(max_attempts=5, base_delay_s=0.05, max_delay_s=2.0)

    def work(_conn: Any) -> None:
        raise psycopg.errors.SerializationFailure("serialization conflict")

    with pytest.raises(OccExhaustedError) as exc_info:
        transaction(work, provider=provider, retry=policy, sleep=sleeps.append)

    assert exc_info.value.attempts == 5
    # 5 attempts -> 4 sleeps, each within the jittered bound (never a storm).
    assert len(sleeps) == 4
    for i, delay in enumerate(sleeps):
        ceiling = min(policy.max_delay_s, policy.base_delay_s * 2**i)
        assert 0.0 <= delay <= ceiling
    # Total elapsed backoff stays bounded (no immediate retry storm).
    assert sum(sleeps) <= sum(min(2.0, 0.05 * 2**i) for i in range(4))


def test_attempts_never_exceed_bound() -> None:
    """The attempt count never exceeds the configured bound."""
    conn = FakeExecutor()
    provider = FakeProvider(conn)
    attempts: list[int] = []
    policy = RetryPolicy(max_attempts=3)

    def work(_conn: Any) -> None:
        attempts.append(1)
        raise _SqlStateError("OC000")  # DSQL OCC shape

    with pytest.raises(OccExhaustedError):
        transaction(work, provider=provider, retry=policy, sleep=lambda _s: None)

    assert len(attempts) == 3


def test_is_retryable_attribute_based() -> None:
    """Retryable detection is attribute-based, never message-based."""
    # Both documented shapes retry.
    assert is_retryable(psycopg.errors.SerializationFailure("conflict"))  # 40001
    assert is_retryable(_SqlStateError("40001"))
    assert is_retryable(_SqlStateError("OC000"))
    diag_error = _SqlStateError("ignored")
    diag_error.diag = types.SimpleNamespace(sqlstate="OC000")  # type: ignore[attr-defined]
    assert is_retryable(diag_error)

    # Other sqlstates do not retry.
    assert not is_retryable(psycopg.errors.UniqueViolation("dup"))  # 23505
    assert not is_retryable(_SqlStateError("23505"))

    # A message that merely mentions a conflict does NOT retry (D-2).
    class _MsgOnly(Exception):
        pass

    assert not is_retryable(_MsgOnly("serialization conflict 40001 OC000"))
    assert not is_retryable(ValueError("40001"))


def test_non_retryable_exception_propagates_unchanged() -> None:
    """Non-retryable exceptions propagate unchanged (no OccExhaustedError)."""
    conn = FakeExecutor()
    provider = FakeProvider(conn)

    def work(_conn: Any) -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        transaction(work, provider=provider, retry=RetryPolicy(), sleep=lambda _s: None)
    assert provider.connect_count == 1


# --------------------------------------------------------------------------
# 4.3 — migration runner
# --------------------------------------------------------------------------


def _write_migrations(directory: Path) -> None:
    (directory / "0001_create_sample_order.sql").write_text(
        "CREATE TABLE IF NOT EXISTS sample_order (id uuid PRIMARY KEY);",
        encoding="utf-8",
    )
    (directory / "0002_sample_order_external_id_idx.sql").write_text(
        "CREATE UNIQUE INDEX ASYNC sample_order_external_id_idx "
        "ON sample_order (external_id);",
        encoding="utf-8",
    )
    (directory / "not-a-migration.sql").write_text("SELECT 1;", encoding="utf-8")


def test_migrate_records_versions_and_waits_for_index_jobs(tmp_path: Path) -> None:
    _write_migrations(tmp_path)
    conn = FakeExecutor(index_job_ids=["job-abc"])

    applied = migrate(conn, tmp_path, sleep=lambda _s: None)

    assert applied == ["0001_create_sample_order", "0002_sample_order_external_id_idx"]
    # Versions recorded in schema_migrations.
    assert conn.migrations == {
        "0001_create_sample_order",
        "0002_sample_order_external_id_idx",
    }
    inserts = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO schema_migrations")
    ]
    assert [p[0] for p in inserts if p] == [
        "0001_create_sample_order",
        "0002_sample_order_external_id_idx",
    ]
    # The async index job was waited on via sys.wait_for_job.
    assert conn.waited_jobs == ["job-abc"]
    # The non-conforming file was ignored.
    assert not any("SELECT 1" in sql for sql, _ in conn.executed)


def test_migrate_waits_for_index_jobs_when_file_carries_comments(
    tmp_path: Path,
) -> None:
    """add-identity-access: migration files document themselves with ``--``
    comment lines; the async-index statement detection must not be defeated
    by them (the design's migration files all carry comments)."""
    (tmp_path / "0001_create_sample_order.sql").write_text(
        "-- 0001 — the sample order table.\n"
        "-- One DDL statement per file (DSQL rule 9).\n"
        "CREATE TABLE IF NOT EXISTS sample_order (id uuid PRIMARY KEY);",
        encoding="utf-8",
    )
    (tmp_path / "0002_sample_order_external_id_idx.sql").write_text(
        "-- 0002 — async index on the natural key.\n"
        "CREATE UNIQUE INDEX ASYNC sample_order_external_id_idx "
        "ON sample_order (external_id);",
        encoding="utf-8",
    )
    conn = FakeExecutor(index_job_ids=["job-cmt"])

    applied = migrate(conn, tmp_path, sleep=lambda _s: None)

    assert applied == ["0001_create_sample_order", "0002_sample_order_external_id_idx"]
    # The commented CREATE INDEX ASYNC was still recognised and waited on.
    assert conn.waited_jobs == ["job-cmt"]


def test_migrate_rerun_is_idempotent(tmp_path: Path) -> None:
    """Already-applied versions are skipped on re-run."""
    _write_migrations(tmp_path)
    conn = FakeExecutor(index_job_ids=["job-abc"])

    first = migrate(conn, tmp_path, sleep=lambda _s: None)
    assert len(first) == 2

    executed_before = len(conn.executed)
    second = migrate(conn, tmp_path, sleep=lambda _s: None)

    assert second == []
    # Only the bookkeeping SELECT/DDL ran again; no DDL re-applied, no new rows.
    ddl_rerun = [
        sql
        for sql, _ in conn.executed[executed_before:]
        if sql.strip()
        .upper()
        .startswith(("CREATE TABLE", "CREATE UNIQUE INDEX", "CREATE INDEX"))
        and "schema_migrations" not in sql
    ]
    assert ddl_rerun == []
    assert conn.migrations == {
        "0001_create_sample_order",
        "0002_sample_order_external_id_idx",
    }


def test_migrate_commits_each_statement_in_its_own_transaction(
    tmp_path: Path,
) -> None:
    """review-code-2: every migration statement (and its bookkeeping insert) is
    committed via ``conn.transaction()`` — against a real autocommit=False
    DSQL connection the DDL would otherwise never commit."""
    _write_migrations(tmp_path)
    conn = FakeExecutor(index_job_ids=["job-abc"])

    migrate(conn, tmp_path, sleep=lambda _s: None)

    # The schema_migrations DDL, each migration DDL, and each bookkeeping
    # insert were all committed (FakeExecutor records committed statements).
    committed_sql = [sql for sql, _ in conn.committed]
    assert any(
        "CREATE TABLE IF NOT EXISTS schema_migrations" in sql for sql in committed_sql
    )
    assert any(
        "CREATE TABLE IF NOT EXISTS sample_order" in sql for sql in committed_sql
    )
    assert any("CREATE UNIQUE INDEX ASYNC" in sql for sql in committed_sql)
    assert (
        sum(
            1
            for sql in committed_sql
            if sql.startswith("INSERT INTO schema_migrations")
        )
        == 2
    )
    # Nothing was left uncommitted/rolled back.
    assert conn.rolled_back == []


# --------------------------------------------------------------------------
# Directory provider factory (board m-2674; ADR-0034): the identity-directory
# provider from GALAXY_DIRECTORY_DSQL_* — None when the host is unset so
# callers fall back to the component provider.
# --------------------------------------------------------------------------


def test_directory_provider_from_env_unset_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GALAXY_DIRECTORY_DSQL_HOST", raising=False)
    assert db.directory_provider_from_env() is None


def test_directory_provider_from_env_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host set → a DsqlConnectionProvider with the documented defaults
    (region us-east-2, user galaxy) — the same shape as the GALAXY_DSQL_*
    default-provider factory."""
    monkeypatch.setenv("GALAXY_DIRECTORY_DSQL_HOST", "dir.cluster.amazonaws.com")
    monkeypatch.delenv("GALAXY_DIRECTORY_DSQL_REGION", raising=False)
    monkeypatch.delenv("GALAXY_DIRECTORY_DSQL_USER", raising=False)
    provider = db.directory_provider_from_env()
    assert isinstance(provider, DsqlConnectionProvider)
    assert provider.cache_key == ("dir.cluster.amazonaws.com", "us-east-2", "galaxy")


def test_directory_provider_from_env_region_and_user_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_DIRECTORY_DSQL_HOST", "dir.cluster.amazonaws.com")
    monkeypatch.setenv("GALAXY_DIRECTORY_DSQL_REGION", "eu-west-1")
    monkeypatch.setenv("GALAXY_DIRECTORY_DSQL_USER", "admin")
    provider = db.directory_provider_from_env()
    assert isinstance(provider, DsqlConnectionProvider)
    assert provider.cache_key == ("dir.cluster.amazonaws.com", "eu-west-1", "admin")
