"""In-memory DSQL fake for the product-catalog handler tests (test-only).

Understands the fixed SQL vocabulary the repository issues (INSERT / SELECT
with WHERE / ORDER BY / LIMIT / OFFSET / COUNT / the ``MAX(version_number)``
aggregate / UPDATE / DELETE over the ``product_*`` tables) so handler tests run
with real read-your-write semantics and no AWS. Rows are stored as dicts and
projected to positional tuples in the SELECT's column order (the repository
maps rows positionally, as psycopg does).

This is a test helper, not shipped surface. Comparison normalises values with
``str()`` so a ``uuid.UUID`` path id matches a stored uuid and a text sub
matches a text column.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

#: The jsonb columns of this schema. psycopg deserializes jsonb to Python
#: objects on read, so the fake parses the JSON string on write — a SELECT then
#: returns a dict, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset({"value_constraints", "payload", "attributes", "modifiers"})

#: The UNIQUE constraints the DDL declares (table → column tuple). The fake
#: enforces them on INSERT with a real ``psycopg.errors.UniqueViolation``
#: (SQLSTATE 23505), so the race-safe duplicate path is exercised end to end
#: (add-reference-data-management: ``UNIQUE (type, code)``).
_UNIQUE_CONSTRAINTS: dict[str, tuple[tuple[str, ...], ...]] = {
    "product_catalog_reference_data": (("type", "code"),),
}

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+ORDER\s+BY\s+(?P<order>\w+(?:\s+(?:ASC|DESC))?"
    r"(?:\s*,\s*\w+(?:\s+(?:ASC|DESC))?)*))?"
    r"(?:\s+LIMIT\s+%s(?:\s+OFFSET\s+%s)?)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MAX_VERSION_RE = re.compile(
    r"SELECT\s+COALESCE\(MAX\(version_number\),\s*0\)\s+FROM\s+product_specification"
    r"\s+WHERE\s+family_key\s*=\s*%s\s+AND\s+environment\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_RE = re.compile(
    r"UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DELETE_RE = re.compile(
    r"DELETE\s+FROM\s+(?P<table>\w+)\s+WHERE\s+(?P<wcol>\w+)\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: One WHERE condition: ``col op %s`` (op in ``= >= <= > <``), ``col = ANY(%s)``,
#: ``col op 'literal'`` (a fixed literal such as the retirement guard's
#: ``status = 'active'``), ``col op now()`` (the database clock — the activation
#: gate's ``valid_from > now()``) or ``col IS [NOT] NULL``. Conditions are joined
#: with AND by the callers; the fake applies them in order.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)\s*(?:(?P<op>>=|<=|<>|=|>|<)\s*(?:ANY\s*\(\s*%s\s*\)|%s|(?P<now>now\s*\(\s*\))|'(?P<lit>[^']*)')"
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
    if isinstance(left, datetime) and isinstance(right, datetime):
        if op == ">=":
            return left >= right
        if op == "<=":
            return left <= right
        if op == ">":
            return left > right
        if op == "<":
            return left < right
        return bool(left != right)  # "<>"
    # Fallback: lexicographic string comparison — the UUID keyset cursor
    # (``id > %s``) and text ordering. The datetime path above is unchanged for
    # date columns (both sides datetimes), so existing gates are unaffected.
    left_s, right_s = str(row_value), str(param)
    if op == ">=":
        return left_s >= right_s
    if op == "<=":
        return left_s <= right_s
    if op == ">":
        return left_s > right_s
    if op == "<":
        return left_s < right_s
    return bool(left_s != right_s)  # "<>"


def _sort_key(value: Any) -> tuple[int, object]:
    parsed = _as_datetime(value)
    if isinstance(parsed, datetime):
        return (1, parsed.timestamp())
    return (0, str(value))


def _parse_order_spec(spec: str) -> list[tuple[str, bool]]:
    """``created_at, id`` / ``recorded_at DESC`` → ``[(col, reverse), ...]``."""
    keys: list[tuple[str, bool]] = []
    for part in spec.split(","):
        tokens = part.split()
        if not tokens:
            continue
        reverse = len(tokens) > 1 and tokens[1].upper() == "DESC"
        keys.append((tokens[0], reverse))
    return keys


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
        if match.group("lit") is not None:
            # A fixed literal (e.g. the retirement guard's status = 'active')
            # — consumes no parameter.
            literal = match.group("lit")
            rows = [row for row in rows if _compare(row.get(col), op, literal)]
            continue
        value: Any
        if match.group("now") is not None:
            # The database clock (the activation gate's valid_from > now()) —
            # consumes no parameter.
            value = datetime.now(UTC)
        else:
            value = params[idx]
            idx += 1
        if re.search(r"ANY", rhs, re.IGNORECASE):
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
    """psycopg-cursor stand-in: ``fetchall()`` and ``rowcount`` are used."""

    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeDSQL:
    """Stateful in-memory DSQL connection (see module docstring)."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self._in_transaction = False
        self._fail_on: str | None = None  # SQL fragment that raises (test hook)
        self._unique_violation_on: str | None = None  # SQL fragment → UniqueViolation

    # -- transaction context manager -------------------------------------
    def transaction(self) -> _Txn:
        return _Txn(self)

    # -- execute ----------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> _Result:
        # Record the params as a tuple (the ``executed`` log's shape) —
        # ``Sequence`` is only the protocol-widened input type.
        self.executed.append((sql, tuple(params) if params is not None else None))
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("DSQL unavailable")
        body = sql.strip().rstrip(";")
        params = tuple(params) if params is not None else ()

        if self._unique_violation_on and self._unique_violation_on in sql:
            import psycopg

            raise psycopg.errors.UniqueViolation(
                f'duplicate key value violates unique constraint "{self._unique_violation_on}"'
            )

        max_version = _MAX_VERSION_RE.match(body)
        if max_version:
            family_key = params[0]
            environment = params[1]
            rows = self.tables.get("product_specification", [])
            max_v = max(
                (
                    int(row["version_number"])
                    for row in rows
                    if str(row.get("family_key")) == str(family_key)
                    and str(row.get("environment") or "dev") == str(environment)
                ),
                default=0,
            )
            return _Result([(max_v,)])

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
        # The family-guard upsert (write-skew serializer, D9): the only
        # ``ON CONFLICT ... DO UPDATE`` statement — increment the existing
        # row's ``row_version`` (the collision the real DSQL raises 40001 on),
        # or insert when the family has no guard row yet.
        if table == "product_promotion_family_guard":
            guard_rows = self.tables.setdefault(table, [])
            family_key = str(row.get("family_key"))
            for guard_row in guard_rows:
                if str(guard_row.get("family_key")) == family_key:
                    guard_row["row_version"] = int(guard_row.get("row_version", 0)) + 1
                    return _Result([])
            guard_rows.append(row)
            return _Result([])
        # Enforce the DDL's UNIQUE constraints (SQLSTATE 23505) — the
        # concurrency guard for creation is the constraint itself.
        for columns in _UNIQUE_CONSTRAINTS.get(table, ()):
            if not all(col in row for col in columns):
                continue
            if any(
                all(str(existing.get(col)) == str(row.get(col)) for col in columns)
                for existing in self.tables.get(table, [])
            ):
                import psycopg

                constraint = "uq_" + "_".join(columns)
                raise psycopg.errors.UniqueViolation(
                    f'duplicate key value violates unique constraint "{constraint}"'
                )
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
            # Stable multi-pass sort, least-significant key first, so a
            # two-column ``ORDER BY created_at, id`` is applied in order.
            for col, reverse in reversed(_parse_order_spec(order)):
                rows.sort(
                    key=lambda row, c=col: _sort_key(row.get(c)),
                    reverse=reverse,
                )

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
                assignments.append((col, params[set_param_count]))
                set_param_count += 1
            else:
                assignments.append((col, _parse_literal(expr)))

        # Identify the rows the WHERE matches (on copies, since _apply_where
        # filters a list), then apply the SET assignments to the live rows.
        where_params = params[set_param_count:]
        live, _ = _apply_where([dict(r) for r in rows], where_clause, where_params)
        live_keys = {tuple(sorted((k, str(v)) for k, v in row.items())) for row in live}

        matched = 0
        for row in rows:
            row_snapshot = tuple(sorted((k, str(v)) for k, v in row.items()))
            if row_snapshot in live_keys:
                matched += 1
                for col, value in assignments:
                    if col in _JSONB_COLUMNS and isinstance(value, str):
                        value = json.loads(value)
                    row[col] = value
        return _Result([], rowcount=matched)

    def _delete(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        wcol = match.group("wcol")
        wvalue = params[0]
        before = len(self.tables.get(table, []))
        self.tables[table] = [
            row
            for row in self.tables.get(table, [])
            if str(row.get(wcol)) != str(wvalue)
        ]
        return _Result([], rowcount=before - len(self.tables[table]))

    # -- test helpers -----------------------------------------------------
    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

    def sql_for(self, fragment: str) -> list[tuple[str, tuple[Any, ...] | None]]:
        return [entry for entry in self.executed if fragment in entry[0]]


class _Txn:
    def __init__(self, conn: FakeDSQL) -> None:
        self._conn = conn
        self._snapshot: dict[str, list[dict[str, Any]]] | None = None

    def __enter__(self) -> None:
        self._conn._in_transaction = True
        # Snapshot the table state so a failed transaction rolls back (the real
        # DSQL aborts the whole transaction on any error — the atomicity of the
        # promotion apply and the sweep's conditional retire depend on it).
        self._snapshot = {
            table: [dict(row) for row in rows]
            for table, rows in self._conn.tables.items()
        }

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        conn = self._conn
        conn._in_transaction = False
        if exc_type is not None and self._snapshot is not None:
            # Rollback: restore the pre-transaction state.
            conn.tables = self._snapshot
        self._snapshot = None


class FakeDSQLProvider:
    """ConnectionProvider returning one fixed :class:`FakeDSQL` connection."""

    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass
