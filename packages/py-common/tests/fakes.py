"""In-memory fakes for library unit tests.

Test-only helpers. The shipped ``galaxy_common.testing`` module (task 8.2)
formalizes these behind the TM-05 guards; until then each test file may use
this local copy.
"""

from __future__ import annotations

from types import TracebackType
from typing import Any


class FakeResult:
    """Stand-in for a psycopg cursor: only ``fetchall()`` is used."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = list(rows)

    def fetchall(self) -> list[Any]:
        return self._rows


class FakeExecutor:
    """Scripted psycopg-Connection fake with real commit/rollback semantics.

    Records every ``execute()`` call and, inside a transaction, whether the
    statements were committed or rolled back. Understands just enough SQL for
    the migrate tests (``schema_migrations`` bookkeeping, ``CREATE INDEX
    ASYNC`` job ids, ``sys.wait_for_job``).
    """

    def __init__(
        self,
        *,
        migrations: set[str] | None = None,
        index_job_ids: list[str] | None = None,
    ) -> None:
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self.committed: list[tuple[str, tuple[Any, ...] | None]] = []
        self.rolled_back: list[tuple[str, tuple[Any, ...] | None]] = []
        self.migrations: set[str] = set(migrations or ())
        self.waited_jobs: list[str] = []
        self._index_job_ids = list(index_job_ids or [])
        self._pending: list[tuple[str, tuple[Any, ...] | None]] = []
        self._in_transaction = False

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> FakeResult:
        self.executed.append((sql, params))
        if sql.startswith("SELECT version FROM schema_migrations"):
            return FakeResult([(version,) for version in sorted(self.migrations)])
        if sql.startswith("INSERT INTO schema_migrations"):
            assert params is not None
            self.migrations.add(str(params[0]))
            return FakeResult([])
        lowered = sql.strip().lower()
        if lowered.startswith(("create index async", "create unique index async")):
            job_id = self._index_job_ids.pop(0) if self._index_job_ids else None
            return FakeResult([(job_id,)] if job_id is not None else [])
        if sql.startswith("SELECT sys.wait_for_job"):
            assert params is not None
            self.waited_jobs.append(str(params[0]))
            return FakeResult([(True,)])
        if self._in_transaction:
            self._pending.append((sql, params))
        return FakeResult([])

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)


class _FakeTransaction:
    def __init__(self, conn: FakeExecutor) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        self._conn._in_transaction = True
        self._conn._pending = []

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        conn = self._conn
        conn._in_transaction = False
        if exc_type is None:
            conn.committed.extend(conn._pending)
        else:
            conn.rolled_back.extend(conn._pending)
        conn._pending = []
        return False


class FakeProvider:
    """ConnectionProvider fake: one fixed connection, records connect/invalidate."""

    def __init__(self, conn: FakeExecutor) -> None:
        self.conn = conn
        self.connect_count = 0
        self.invalidated: list[Any] = []

    def connect(self) -> FakeExecutor:
        self.connect_count += 1
        return self.conn

    def invalidate(self, conn: Any) -> None:
        self.invalidated.append(conn)
