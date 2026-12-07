"""Scripted/in-memory DSQL fakes for the service-catalog unit tests (test-only).

``ScriptedDB`` records every statement, answers by SQL fragment and tracks
commit/rollback per transaction (like ``galaxy_common.testing.FakeExecutor``);
``StoreDB`` additionally keeps ``INSERT … ON CONFLICT DO NOTHING`` rows so seed
idempotency can be asserted on the final row set.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from types import TracebackType
from typing import Any

Handler = Callable[[tuple[Any, ...]], "Result | Sequence[Any] | int | None"]


class Result:
    def __init__(self, rows: Sequence[Sequence[Any]] = (), rowcount: int = 0) -> None:
        self._rows = [tuple(r) for r in rows]
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class ScriptedDB:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.committed: list[tuple[str, tuple[Any, ...]]] = []
        self.rolled_back: list[tuple[str, tuple[Any, ...]]] = []
        self._pending: list[tuple[str, tuple[Any, ...]]] = []
        self._in_tx = False
        self._handlers: list[tuple[str, list[Any]]] = []

    # -- scripting -------------------------------------------------------
    def on(self, fragment: str, *responses: Any) -> None:
        """Respond to statements containing ``fragment``; the last response repeats.

        A response is a ``Result``, rows (list of tuples), an int rowcount, an
        exception instance (raised) or a callable ``params -> response``.
        """
        self._handlers.append((fragment, list(responses)))

    # -- Executor protocol ----------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
        p = tuple(params) if params is not None else ()
        self.executed.append((sql, p))
        if self._in_tx:
            self._pending.append((sql, p))
        for fragment, queue in self._handlers:
            if fragment in sql:
                response = queue.pop(0) if len(queue) > 1 else queue[0]
                if callable(response):
                    response = response(p)
                if isinstance(response, BaseException):
                    raise response
                if isinstance(response, Result):
                    return response
                if isinstance(response, int):
                    return Result((), response)
                if response is None:
                    return Result()
                return Result(response, len(response))
        return Result((), 1)

    def transaction(self) -> _Tx:
        return _Tx(self)

    # -- inspection ------------------------------------------------------
    def sql(self) -> list[str]:
        return [s for s, _ in self.executed]

    def index_of(self, fragment: str, start: int = 0) -> int:
        for i, (s, _) in enumerate(self.executed[start:], start):
            if fragment in s:
                return i
        raise AssertionError(f"no statement containing {fragment!r}")

    def writes(self) -> list[str]:
        return [
            s
            for s in self.sql()
            if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]


class _Tx:
    def __init__(self, db: ScriptedDB) -> None:
        self._db = db

    def __enter__(self) -> None:
        self._db._in_tx = True
        self._db._pending = []

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        db = self._db
        db._in_tx = False
        (db.rolled_back if exc_type else db.committed).extend(db._pending)
        db._pending = []


class Provider:
    def __init__(self, db: ScriptedDB) -> None:
        self.db = db

    def connect(self) -> ScriptedDB:
        return self.db


_INSERT = re.compile(
    r"INSERT INTO (\w+) \(([^)]*)\) VALUES \((.*?)\)\s*(ON CONFLICT DO NOTHING)?\s*$",
    re.DOTALL,
)
_ATTACH = re.compile(r"UPDATE service_catalog_spec SET fulfillment_pattern_id = %s")


class StoreDB(ScriptedDB):
    """Keeps inserted rows (``ON CONFLICT DO NOTHING`` by id) for seed tests."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: dict[str, dict[str, dict[str, Any]]] = {}

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
        p = tuple(params) if params is not None else ()
        self.executed.append((sql, p))
        if self._in_tx:
            self._pending.append((sql, p))
        m = _INSERT.match(sql.strip())
        if m:
            table, cols, vals, _ = m.groups()
            names = [c.strip() for c in cols.split(",")]
            exprs = [v.strip() for v in vals.split(",")]
            row: dict[str, Any] = {}
            i = 0
            for name, expr in zip(names, exprs, strict=True):
                if expr.startswith("%s"):
                    row[name] = p[i]
                    i += 1
                else:
                    row[name] = expr
            rows = self.tables.setdefault(table, {})
            if row["id"] in rows:
                return Result((), 0)
            rows[row["id"]] = row
            return Result((), 1)
        if _ATTACH.match(sql):
            spec = self.tables["service_catalog_spec"].get(p[1])
            if spec is not None and spec.get("fulfillment_pattern_id") is None:
                spec["fulfillment_pattern_id"] = p[0]
                return Result((), 1)
            return Result((), 0)
        raise AssertionError(f"StoreDB: unsupported SQL {sql!r}")

    def snapshot(self) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            t: {k: dict(v) for k, v in rows.items()} for t, rows in self.tables.items()
        }
