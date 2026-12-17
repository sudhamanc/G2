"""In-memory DSQL fake for the product-ordering handler tests (test-only).

Understands the fixed SQL vocabulary the repository issues (INSERT / SELECT
with WHERE / ORDER BY (ASC|DESC) / LIMIT / OFFSET / COUNT / UPDATE with
``now()`` literals / ``= ANY(%s)`` / ``IS [NOT] NULL`` / ``col->>'key'``
jsonb extraction / the conditional ``INSERT … WHERE NOT EXISTS`` fold of the
intake-reject audit entry — RC-AUD-1) so handler tests run with real
read-your-write semantics and no AWS. Rows are stored as dicts and projected
to positional tuples in the SELECT's column order (the repository maps rows
positionally, as psycopg does).

This is a test helper, not shipped surface. Comparison normalises values with
``str()`` so a ``uuid.UUID`` path id matches a stored uuid and a text sub
matches a text column.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

#: The jsonb columns of this schema. psycopg deserializes jsonb to Python
#: objects on read, so the fake parses the JSON string on write — a SELECT then
#: returns a dict, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset(
    {
        "order_payload",
        "item_payload",
        "ponr_report",
        "payload",
        "condition",
        "ordered_value",
        "contracted_value",
        "contracted_value_validation",
        # add-entity-audit-trail: the never-queried value maps.
        "old_values",
        "new_values",
        "context",
    }
)

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
#: The conditional INSERT (the reject entry's natural-key fold — RC-AUD-1,
#: design D4): ``INSERT INTO t (cols) SELECT %s, … WHERE NOT EXISTS (SELECT 1
#: FROM t2 WHERE …)``. The row is inserted only when the fold predicate
#: matches nothing; the statement's params are the row values first, the fold
#: predicate's params after.
_INSERT_SELECT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*"
    r"SELECT\s+(?P<ph>[^()]*?)\s*"
    r"WHERE\s+NOT\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+(?P<fold_table>\w+)"
    r"\s+WHERE\s+(?P<fold_where>.+?)\s*\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+ORDER\s+BY\s+(?P<order>.+?))?"
    r"(?:\s+LIMIT\s+%s(?:\s+OFFSET\s+%s)?)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: One ORDER BY term: ``col [ASC|DESC]`` (comma-separated terms are applied
#: as successive stable sorts — the rule tables order by ``priority, created_at``).
_ORDER_TERM_RE = re.compile(r"(\w+)(?:\s+(ASC|DESC))?", re.IGNORECASE)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_RE = re.compile(
    r"UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: One WHERE condition: ``col op %s`` (op in ``= >= <= > <``, ``= ANY(%s)``),
#: ``col->>'key' op %s`` (a jsonb text extraction — the reject fold's
#: ``context->>'reasonCode'`` predicate; queryable, not indexable) or
#: ``col IS [NOT] NULL``. Conditions are joined with AND by the callers; the
#: fake applies them in order.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)(?:\s*->>\s*'(?P<key>[^']+)')?"
    r"\s*(?:(?P<op>>=|<=|<>|=|>|<)\s*(?:ANY\s*\(\s*%s\s*\)|%s)"
    r"|IS\s+(?P<not>NOT\s+)?NULL)",
    re.IGNORECASE,
)


def _as_datetime(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def _compare(row_value: Any, op: str, param: Any) -> bool:
    if op == "=":
        return str(row_value) == str(param)
    left = _as_datetime(row_value)
    right = _as_datetime(param)
    if not isinstance(left, datetime) or not isinstance(right, datetime):
        return False
    if op == ">=":
        return left >= right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == "<":
        return left < right
    return bool(left != right)  # "<>"


def _sort_key(value: Any) -> tuple[int, object]:
    parsed = _as_datetime(value)
    if isinstance(parsed, datetime):
        return (1, parsed.timestamp())
    return (0, str(value))


def _apply_where(
    rows: list[dict[str, Any]], where: str, params: tuple[Any, ...]
) -> tuple[list[dict[str, Any]], int]:
    """Apply an AND-joined WHERE clause; returns the rows and the param cursor."""
    idx = 0
    for condition in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
        match = _WHERE_COND_RE.search(condition)
        assert match, f"FakeDSQL: unsupported WHERE condition {condition!r}"
        col = match.group("col")
        rhs = match.group(0)
        if match.group("op") is None:
            # IS [NOT] NULL — consumes no parameter.
            is_null = match.group("not") is None
            if is_null:
                rows = [row for row in rows if row.get(col) is None]
            else:
                rows = [row for row in rows if row.get(col) is not None]
            continue
        op = match.group("op")
        value = params[idx]
        idx += 1
        key = match.group("key")
        if key is not None:
            # ``col->>'key'`` — a jsonb text extraction (the reject fold's
            # ``context->>'reasonCode'`` predicate).
            rows = [
                row
                for row in rows
                if _compare(
                    row.get(col).get(key) if isinstance(row.get(col), dict) else None,
                    op,
                    value,
                )
            ]
        elif re.search(r"ANY", rhs, re.IGNORECASE):
            allowed = {str(item) for item in value}
            rows = [row for row in rows if str(row.get(col)) in allowed]
        else:
            rows = [row for row in rows if _compare(row.get(col), op, value)]
    return rows, idx


def _split_cols(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_literal(expr: str) -> Any:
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
        self._fail_on: str | None = None  # SQL fragment that raises (test hook)
        self._unique_violation_on: str | None = None  # SQL fragment → UniqueViolation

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

        if self._unique_violation_on and self._unique_violation_on in sql:
            import psycopg

            raise psycopg.errors.UniqueViolation(
                f'duplicate key value violates unique constraint "{self._unique_violation_on}"'
            )

        count = _COUNT_RE.match(body)
        if count:
            table = count.group("table")
            rows = [dict(row) for row in self.tables.get(table, [])]
            where = count.group("where")
            if where:
                rows, _ = _apply_where(rows, where, params)
            return _Result([(len(rows),)])

        conditional = _INSERT_SELECT_RE.match(body)
        if conditional:
            return self._insert_if_absent(conditional, params)

        insert = _INSERT_RE.match(body)
        if insert:
            return self._insert(insert, params)

        update = _UPDATE_RE.match(body)
        if update:
            return self._update(update, params)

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
                value = params[param_idx]
                if col in _JSONB_COLUMNS and isinstance(value, str):
                    value = json.loads(value)
                row[col] = value
                param_idx += 1
            else:
                row[col] = _parse_literal(expr)
        # ``ON CONFLICT DO NOTHING`` (the idempotent seed pattern): skip when
        # a row with the same ``id`` already exists (the fake has no real
        # unique constraints, so the seed's conflict target is honoured here).
        if "on conflict do nothing" in match.string.lower() and "id" in cols:
            existing = self.tables.get(table, [])
            if any(
                str(existing_row.get("id")) == str(row.get("id"))
                for existing_row in existing
            ):
                return _Result([])
        self.tables.setdefault(table, []).append(row)
        return _Result([])

    def _insert_if_absent(
        self, match: re.Match[str], params: tuple[Any, ...]
    ) -> _Result:
        """The conditional INSERT (RC-AUD-1 fold): insert the row only when
        the ``NOT EXISTS`` fold predicate matches nothing — the fake applies
        the predicate over the fold table's rows with the statement's trailing
        params, exactly as the real DSQL would within the transaction."""
        table = match.group("table")
        cols = _split_cols(match.group("cols"))
        value_exprs = [v.strip() for v in match.group("ph").split(",")]
        assert all(expr == "%s" for expr in value_exprs), (
            f"FakeDSQL: conditional INSERT expects %s placeholders, got {value_exprs!r}"
        )
        fold_table = match.group("fold_table")
        fold_where = match.group("fold_where")
        # The row's values come first, the fold predicate's params after.
        row_params = params[: len(cols)]
        fold_params = params[len(cols) :]
        candidates = [dict(row) for row in self.tables.get(fold_table, [])]
        matched, _ = _apply_where(candidates, fold_where, fold_params)
        if matched:
            return _Result([])  # the fold key exists — the insert folds away
        row: dict[str, Any] = {}
        for col, value in zip(cols, row_params):
            if col in _JSONB_COLUMNS and isinstance(value, str):
                value = json.loads(value)
            row[col] = value
        self.tables.setdefault(table, []).append(row)
        return _Result([])

    def _select(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        rows = [dict(row) for row in self.tables.get(table, [])]
        idx = 0  # param cursor (WHERE first, then LIMIT/OFFSET)

        where = match.group("where")
        if where:
            rows, idx = _apply_where(rows, where, params)

        order = match.group("order")
        if order:
            terms: list[tuple[str, bool]] = []
            for part in order.split(","):
                term = _ORDER_TERM_RE.match(part.strip())
                if term:
                    terms.append(
                        (term.group(1), (term.group(2) or "ASC").upper() == "DESC")
                    )
            # Successive stable sorts, last key first — the standard
            # multi-column ORDER BY semantics.
            for col, reverse in reversed(terms):
                rows.sort(key=lambda row: _sort_key(row.get(col)), reverse=reverse)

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
        set_clause = match.group("sets")
        where_clause = match.group("where")
        rows = self.tables.get(table, [])

        # Parse the SET assignments FIRST — they consume the leading params, so
        # the WHERE clause's params start after them.
        assignments: list[tuple[str, Any]] = []
        set_param_count = 0
        for part in set_clause.split(","):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"(\w+)\s*=\s*(.+)", part)
            if not m:
                continue
            col, expr = m.group(1), m.group(2).strip()
            if expr == "%s":
                value = params[set_param_count]
                set_param_count += 1
                if col in _JSONB_COLUMNS and isinstance(value, str):
                    value = json.loads(value)
                assignments.append((col, value))
            else:
                assignments.append((col, _parse_literal(expr)))

        # Identify the rows the WHERE matches (on copies, since _apply_where
        # filters a list), then apply the SET assignments to the live rows.
        where_params = params[set_param_count:]
        live, _ = _apply_where([dict(r) for r in rows], where_clause, where_params)
        live_keys = {tuple(sorted((k, str(v)) for k, v in row.items())) for row in live}

        for row in rows:
            row_snapshot = tuple(sorted((k, str(v)) for k, v in row.items()))
            if row_snapshot in live_keys:
                for col, value in assignments:
                    row[col] = value
        return _Result([])

    # -- test helpers -----------------------------------------------------
    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

    def sql_for(self, fragment: str) -> list[tuple[str, tuple[Any, ...] | None]]:
        return [entry for entry in self.executed if fragment in entry[0]]


class _Txn:
    """Transaction context manager with **real rollback semantics**: the
    tables are snapshotted on entry and restored when the block raises, so a
    failed command stores nothing (the real DSQL rolls back)."""

    def __init__(self, conn: FakeDSQL) -> None:
        self._conn = conn
        self._snapshot: dict[str, list[dict[str, Any]]] | None = None

    def __enter__(self) -> None:
        self._conn._in_transaction = True
        self._snapshot = copy.deepcopy(self._conn.tables)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._conn._in_transaction = False
        if exc_type is not None and self._snapshot is not None:
            # Rollback: restore the pre-transaction state.
            self._conn.tables = self._snapshot


class FakeDSQLProvider:
    """ConnectionProvider returning one fixed :class:`FakeDSQL` connection."""

    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass
