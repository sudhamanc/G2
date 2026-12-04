"""In-memory DSQL fake for the identity-access handler tests (test-only).

Understands the fixed SQL vocabulary the handlers issue (INSERT / SELECT with
WHERE / ORDER BY / LIMIT / UPDATE / DELETE / COUNT over the ``identity_*``
tables) so handler tests run with real read-your-write semantics and no AWS.
Rows are stored as dicts and projected to positional tuples in the SELECT's
column order (the handlers map rows positionally, as psycopg does).

This is a test helper, not shipped surface. Comparison normalises values with
``str()`` so a ``uuid.UUID`` path id matches a stored uuid and a text sub
matches a text column.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+ORDER\s+BY\s+(?P<order>\w+)(?:\s+(?P<dir>ASC|DESC))?)?"
    r"(?:\s+LIMIT\s+%s(?:\s+OFFSET\s+%s)?)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+(?P<table>\w+)\s*$", re.IGNORECASE
)
_UPDATE_RE = re.compile(
    r"UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)\s+WHERE\s+(?P<wcol>\w+)\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DELETE_RE = re.compile(
    r"DELETE\s+FROM\s+(?P<table>\w+)\s+WHERE\s+(?P<wcol>\w+)\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_WHERE_EQ_RE = re.compile(r"(?P<col>\w+)\s*=\s*%s")


def _split_cols(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_literal(expr: str) -> Any:
    """Parse a SQL value expression: ``%s`` is a param (handled by callers);
    here we parse the literal forms the handlers use (``'text'``, ``now()``)."""
    expr = expr.strip()
    if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
        return expr[1:-1]
    if expr.lower() == "now()":
        return datetime.now(UTC)
    return expr


class _Result:
    """psycopg-cursor stand-in: only ``fetchall()`` is used."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeDSQL:
    """Stateful in-memory DSQL connection (see module docstring)."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self._in_transaction = False
        self._fail_on: str | None = None  # SQL fragment that raises (TM-05 test)

    # -- transaction context manager -------------------------------------
    def transaction(self) -> _Txn:
        return _Txn(self)

    # -- execute ----------------------------------------------------------
    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> _Result:
        self.executed.append((sql, params))
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("DSQL unavailable")
        body = sql.strip().rstrip(";")
        params = tuple(params) if params is not None else ()

        count = _COUNT_RE.match(body)
        if count:
            table = count.group("table")
            return _Result([(len(self.tables.get(table, [])),)])

        insert = _INSERT_RE.match(body)
        if insert:
            return self._insert(insert, params)

        update = _UPDATE_RE.match(body)
        if update:
            return self._update(update, params)

        delete = _DELETE_RE.match(body)
        if delete:
            return self._delete(delete, params)

        select = _SELECT_RE.match(body)
        if select:
            return self._select(select, params)

        raise AssertionError(f"FakeDSQL: unrecognised SQL: {sql!r}")

    # -- operations -------------------------------------------------------
    def _insert(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        cols = _split_cols(match.group("cols"))
        value_exprs = [v.strip() for v in match.group("ph").split(",")]
        row: dict[str, Any] = {}
        param_idx = 0
        for col, expr in zip(cols, value_exprs):
            if expr == "%s":
                row[col] = params[param_idx]
                param_idx += 1
            else:
                row[col] = _parse_literal(expr)
        self.tables.setdefault(table, []).append(row)
        return _Result([])

    def _select(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        rows = [dict(row) for row in self.tables.get(table, [])]
        idx = 0  # param cursor (WHERE first, then LIMIT/OFFSET)

        where = match.group("where")
        if where:
            where_match = _WHERE_EQ_RE.search(where)
            assert where_match, f"FakeDSQL: unsupported WHERE {where!r}"
            col = where_match.group("col")
            value = params[idx]
            idx += 1
            rows = [row for row in rows if str(row.get(col)) == str(value)]

        order = match.group("order")
        if order:
            reverse = (match.group("dir") or "ASC").upper() == "DESC"
            rows.sort(key=lambda row: str(row.get(order, "")), reverse=reverse)

        cols_raw = match.group("cols").strip()
        cols = _split_cols(cols_raw)
        projected = [tuple(row.get(col) for col in cols) for row in rows]

        body = match.string
        if re.search(r"LIMIT\s+%s", body):
            limit = params[idx]
            idx += 1
            offset = 0
            if re.search(r"OFFSET\s+%s", body):
                offset = params[idx]
                idx += 1
            projected = projected[offset : offset + limit]
        return _Result(projected)

    def _update(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        wcol = match.group("wcol")
        wvalue = params[-1]
        set_clause = match.group("sets")
        # Parse assignments: `col = %s` (param) or `col = <literal>` ('text',
        # now()). Params are consumed in order of appearance; the WHERE value
        # is the final param.
        assignments: list[tuple[str, Any]] = []
        param_idx = 0
        for part in set_clause.split(","):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"(\w+)\s*=\s*(.+)", part)
            if not m:
                continue
            col, expr = m.group(1), m.group(2).strip()
            if expr == "%s":
                assignments.append((col, params[param_idx]))
                param_idx += 1
            else:
                assignments.append((col, _parse_literal(expr)))
        for row in self.tables.get(table, []):
            if str(row.get(wcol)) == str(wvalue):
                for col, value in assignments:
                    row[col] = value
        return _Result([])

    def _delete(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        wcol = match.group("wcol")
        wvalue = params[0]
        self.tables[table] = [
            row
            for row in self.tables.get(table, [])
            if str(row.get(wcol)) != str(wvalue)
        ]
        return _Result([])

    # -- test helpers -----------------------------------------------------
    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

    def sql_for(self, fragment: str) -> list[tuple[str, tuple[Any, ...] | None]]:
        return [entry for entry in self.executed if fragment in entry[0]]


class _Txn:
    def __init__(self, conn: FakeDSQL) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        self._conn._in_transaction = True

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._conn._in_transaction = False


class FakeDSQLProvider:
    """ConnectionProvider returning one fixed :class:`FakeDSQL` connection."""

    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass
