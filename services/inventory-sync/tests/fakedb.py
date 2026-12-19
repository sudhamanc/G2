"""In-memory DSQL fake for the inventory-sync handler tests (test-only).

Extends the product-ordering ``fakedb`` precedent with the three things this
component's repository needs:

1. **``rowcount`` on UPDATE** — the guarded transitions check
   ``rows_affected == 1`` (the fake's ``_Result`` carries it);
2. **UNIQUE enforcement** — ``inventory_update.idempotency_key`` and the
   ``inventory_projection`` grain raise ``psycopg.errors.UniqueViolation``
   (the cross-entry guard, D3);
3. **``NULL`` literals** in SET clauses (``confirm_by = NULL``).

Understands the fixed SQL vocabulary the repository issues (INSERT / SELECT
with WHERE / ORDER BY (ASC|DESC) / LIMIT / OFFSET / COUNT / UPDATE with
``now()`` literals / ``= ANY(%s)`` / ``IS [NOT] NULL`` / the single
``entry JOIN batch`` of the due-entry scan — merged rows carry qualified
keys) so handler tests run with real read-your-write semantics and no AWS. Rows are stored as dicts and
projected to positional tuples in the SELECT's column order (the repository
maps rows positionally, as psycopg does).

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

import psycopg

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

#: The jsonb columns of this schema. psycopg deserializes jsonb to Python
#: objects on read, so the fake parses the JSON string on write — a SELECT then
#: returns a dict, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset({"payload"})

#: The UNIQUE constraints the fake enforces (table → tuple of columns).
_UNIQUE_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "inventory_update": (("idempotency_key",),),
    "inventory_projection": (
        ("order_id", "order_item_id", "site_id", "inventory_type"),
    ),
    # The adoption tables (add-installed-base-read-and-adopt): the batch's
    # UNIQUE(idempotency_key) is the cross-entry, cross-principal resubmission
    # guard; the entry's is the per-entry key (<batchId>#e<index>).
    "adoption_batch": (("idempotency_key",),),
    "adoption_entry": (
        ("idempotency_key",),
        ("batch_id", "entry_index"),
    ),
}

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+(?P<alias>(?!WHERE\b|ORDER\b|LIMIT\b)\w+))?"
    r"(?:\s+JOIN\s+(?P<jtable>\w+)(?:\s+(?P<jalias>(?!ON\b)\w+))?"
    r"\s+ON\s+(?P<jleft>\w+\.\w+)\s*=\s*(?P<jright>\w+\.\w+))?"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+ORDER\s+BY\s+(?:(?P<oalias>\w+)\.)?(?P<order>\w+)"
    r"(?:\s+(?P<dir>ASC|DESC))?)?"
    r"(?:\s+LIMIT\s+%s(?:\s+OFFSET\s+%s)?)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_RE = re.compile(
    r"UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: One WHERE condition: ``[alias.]col op %s`` (op in ``>= <= <> = > <``,
#: ``= ANY(%s)`` or a quoted string literal) or ``[alias.]col IS [NOT] NULL``.
#: Conditions are joined with AND by the callers; the fake applies them in
#: order. The optional ``alias.`` prefix resolves against the qualified keys
#: of a JOIN's merged rows.
_WHERE_COND_RE = re.compile(
    r"(?:(?P<tbl>\w+)\.)?(?P<col>\w+)\s*(?:(?P<op>>=|<=|<>|=|>|<)\s*(?:ANY\s*\(\s*%s\s*\)|%s|'[^']*')"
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
        tbl = match.group("tbl")
        col = match.group("col")
        # A qualified condition (``b.state``) resolves against the JOIN's
        # merged rows' qualified keys; an unqualified one against plain keys.
        key = f"{tbl}.{col}" if tbl else col
        rhs = match.group(0)
        if match.group("op") is None:
            # IS [NOT] NULL — consumes no parameter.
            is_null = match.group("not") is None
            if is_null:
                rows = [row for row in rows if row.get(key) is None]
            else:
                rows = [row for row in rows if row.get(key) is not None]
            continue
        op = match.group("op")
        rhs_value = rhs[rhs.index(op) + len(op) :].strip()
        if rhs_value.startswith("'"):
            # A quoted string literal — consumes no parameter.
            value: Any = rhs_value.strip("'")
        else:
            value = params[idx]
            idx += 1
        if re.search(r"ANY", rhs, re.IGNORECASE):
            allowed = {str(item) for item in value}
            rows = [row for row in rows if str(row.get(key)) in allowed]
        else:
            rows = [row for row in rows if _compare(row.get(key), op, value)]
    return rows, idx


def _split_cols(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_literal(expr: str) -> Any:
    expr = expr.strip()
    if expr.upper() == "NULL":
        return None
    if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
        return expr[1:-1]
    if expr.lower() == "now()":
        return datetime.now(UTC)
    return expr


def _join_matches(
    primary: dict[str, Any],
    joined: dict[str, Any],
    left: str,
    right: str,
    alias: str,
    jalias: str,
) -> bool:
    """One ``a.col = b.col`` JOIN condition: each side resolves against the
    row whose alias it names (the other side's row)."""

    def resolve(
        ref: str, own: dict[str, Any], own_alias: str, other: dict[str, Any]
    ) -> Any:
        ref_alias, _, ref_col = ref.partition(".")
        if ref_alias == own_alias:
            return own.get(ref_col)
        return other.get(ref_col)

    return str(resolve(left, primary, alias, joined)) == str(
        resolve(right, joined, jalias, primary)
    )


class _Result:
    """psycopg-cursor stand-in: ``fetchall()`` for SELECTs, ``rowcount`` for
    UPDATEs (the guarded transitions check it)."""

    def __init__(
        self, rows: list[tuple[Any, ...]], *, rowcount: int | None = None
    ) -> None:
        self._rows = rows
        self.rowcount = rowcount if rowcount is not None else len(rows)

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
        self._enforce_unique(table, row)
        self.tables.setdefault(table, []).append(row)
        return _Result([])

    def _enforce_unique(self, table: str, row: dict[str, Any]) -> None:
        for columns in _UNIQUE_KEYS.get(table, ()):
            # Real unique indexes treat NULLs as distinct (the adoption-grain
            # projection rows carry NULL order refs — the grain CHECK, not the
            # unique key, pins them); a row with a NULL in the key columns can
            # never collide.
            if any(row.get(col) is None for col in columns):
                continue
            existing = self.tables.get(table, [])
            for other in existing:
                if all(str(other.get(col)) == str(row.get(col)) for col in columns):
                    raise psycopg.errors.UniqueViolation(
                        f"duplicate key value violates unique constraint "
                        f'"uq_{table}_{"_".join(columns)}"'
                    )

    def _select(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        alias = match.group("alias") or table
        jtable = match.group("jtable")
        if jtable:
            # The JOIN's merged rows carry **qualified keys** (``e.id``,
            # ``b.state``) so colliding column names (both tables have ``id``
            # and ``state``) never alias each other; the WHERE/ORDER BY/
            # projection resolve them by their qualified names.
            jalias = match.group("jalias") or jtable
            jleft, jright = str(match.group("jleft")), str(match.group("jright"))
            rows: list[dict[str, Any]] = []
            for row in self.tables.get(table, []):
                for jrow in self.tables.get(jtable, []):
                    if _join_matches(row, jrow, jleft, jright, alias, jalias):
                        merged = {f"{alias}.{k}": v for k, v in row.items()}
                        merged.update({f"{jalias}.{k}": v for k, v in jrow.items()})
                        rows.append(merged)
        else:
            rows = [dict(row) for row in self.tables.get(table, [])]
        idx = 0  # param cursor (WHERE first, then LIMIT/OFFSET)

        where = match.group("where")
        if where:
            rows, idx = _apply_where(rows, where, params)

        order = match.group("order")
        if order:
            reverse = (match.group("dir") or "ASC").upper() == "DESC"
            oalias = match.group("oalias")
            order_key = (
                f"{oalias}.{order}"
                if oalias
                else (f"{alias}.{order}" if jtable else order)
            )
            rows.sort(key=lambda row: _sort_key(row.get(order_key)), reverse=reverse)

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

        affected = 0
        for row in rows:
            row_snapshot = tuple(sorted((k, str(v)) for k, v in row.items()))
            if row_snapshot in live_keys:
                for col, value in assignments:
                    row[col] = value
                affected += 1
        return _Result([], rowcount=affected)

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
