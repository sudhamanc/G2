"""In-memory DSQL fake for the orchestration repository tests (test-only).

Adapted from the ``service-ordering`` fake for the orchestration SQL
vocabulary: the fixed statement shapes the repository issues (INSERT —
including ``ON CONFLICT (pk) DO UPDATE`` — SELECT with WHERE / ORDER BY /
LIMIT / OFFSET / COUNT, UPDATE with ``now()`` literals, ``= ANY(%s)``,
``IS [NOT] NULL``, ``IS [NOT] DISTINCT FROM %s`` and the monotonic
``col = col OR %s`` SET form). Rows are stored as dicts and projected to
positional tuples in the SELECT's column order (the repository maps rows
positionally, as psycopg does).

This is a test helper, not shipped surface. Comparison normalises values
with ``str()`` so a ``uuid.UUID`` path id matches a stored uuid and a text
sub matches a text column.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

#: The jsonb columns of this schema. psycopg deserializes jsonb to Python
#: objects on read, so the fake parses the JSON string on write — a SELECT
#: then returns a dict, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset(
    {
        "depends_on",
        "external_refs",
        "resume_state",
        "payload",
        "diff",
        "rejection_report",
        # add-entity-audit-trail: the never-queried value maps + the plan
        # item's build inputs (input_values).
        "old_values",
        "new_values",
        "context",
        "input_values",
        # add-capability-registry: the plan item's completion data (jsonb
        # dict) and the manual task's characteristics snapshot (jsonb list);
        # never filtered, indexed or sorted.
        "completion_data",
        "characteristics",
    }
)

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)"
    r"(?:\s*ON CONFLICT \((?P<conf>\w+)\) DO UPDATE SET (?P<sets>.+))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: One ORDER BY key (``col`` or ``col ASC|DESC``) and a comma-separated
#: multi-key clause (e.g. the manual-task list's ``created_at DESC, id DESC``).
_ORDER_ITEM = r"\w+(?:\s+(?:ASC|DESC))?"
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    rf"(?:\s+ORDER\s+BY\s+(?P<order>{_ORDER_ITEM}(?:\s*,\s*{_ORDER_ITEM})*))?"
    r"(?:\s+LIMIT\s+%s(?:\s+OFFSET\s+%s)?)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: The ORDER BY clause of a SELECT body, with ``_select`` sorting by every key
#: in priority order (per-key ``ASC|DESC``; the least-significant key sorts
#: first so the stable sort preserves the earlier keys).
_ORDER_BY_RE = re.compile(
    r"\bORDER\s+BY\s+(?P<clause>.+?)(?=\s+LIMIT\s+%s|\s*$)",
    re.IGNORECASE | re.DOTALL,
)
_ORDER_KEY_RE = re.compile(r"(?P<col>\w+)(?:\s+(?P<dir>ASC|DESC))?", re.IGNORECASE)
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
#: ``col IS [NOT] DISTINCT FROM %s`` or ``col IS [NOT] NULL``. Conditions are
#: joined with AND by the callers; the fake applies them in order.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)\s*(?:(?P<op>>=|<=|<>|=|>|<)\s*(?:ANY\s*\(\s*%s\s*\)|%s)"
    r"|IS\s+(?P<not>NOT\s+)?DISTINCT\s+FROM\s+%s"
    r"|IS\s+(?P<not_null>NOT\s+)?NULL)",
    re.IGNORECASE,
)
#: The monotonic SET form ``col = col OR %s`` (the ``past_ponr`` guard).
_OR_SET_RE = re.compile(r"(?P<col>\w+)\s*=\s*(?P=col)\s+OR\s+%s", re.IGNORECASE)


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


def _is_distinct(left: Any, right: Any) -> bool:
    """Postgres ``IS DISTINCT FROM``: NULLs compare equal, so distinct is the
    negation of ``(both NULL) or equal``."""
    if left is None and right is None:
        return False
    return bool(left != right)


def _sort_key(value: Any) -> tuple[int, object]:
    parsed = _as_datetime(value)
    if isinstance(parsed, datetime):
        return (1, parsed.timestamp())
    return (0, str(value))


def _parse_order_by(sql: str) -> list[tuple[str, bool]]:
    """The ``(column, descending)`` keys of a SELECT's ``ORDER BY`` clause, in
    priority order. Accepts multi-key comma-separated clauses with a per-key
    ``ASC|DESC`` (e.g. ``ORDER BY created_at DESC, id DESC``) and preserves
    the single-key form."""
    order_match = _ORDER_BY_RE.search(sql)
    if not order_match:
        return []
    keys: list[tuple[str, bool]] = []
    for part in order_match.group("clause").split(","):
        part = part.strip()
        if not part:
            continue
        key_match = _ORDER_KEY_RE.fullmatch(part)
        assert key_match, f"FakeDSQL: unsupported ORDER BY key {part!r}"
        keys.append(
            (
                key_match.group("col"),
                (key_match.group("dir") or "ASC").upper() == "DESC",
            )
        )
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
        if re.search(r"NULL\s*$", condition.strip(), re.IGNORECASE):
            # IS [NOT] NULL — consumes no parameter.
            is_null = match.group("not_null") is None
            if is_null:
                rows = [row for row in rows if row.get(col) is None]
            else:
                rows = [row for row in rows if row.get(col) is not None]
            continue
        if match.group("op") is None:
            # IS [NOT] DISTINCT FROM %s — consumes one parameter.
            value = params[idx]
            idx += 1
            rows = [
                row
                for row in rows
                if (
                    _is_distinct(row.get(col), value)
                    if match.group("not") is None
                    else not _is_distinct(row.get(col), value)
                )
            ]
            continue
        op = match.group("op")
        value = params[idx]
        idx += 1
        if re.search(r"ANY", match.group(0), re.IGNORECASE):
            allowed = {str(item) for item in value}
            rows = [row for row in rows if str(row.get(col)) in allowed]
        else:
            rows = [row for row in rows if _compare(row.get(col), op, value)]
    return rows, idx


#: The DDL column defaults the real database applies on INSERT for columns
#: the statement omits (the fake stores rows verbatim, so it must apply them
#: to keep read-your-write semantics faithful). Mirrors the migration DDL.
_DEFAULTS: dict[str, dict[str, Any]] = {
    "orchestration_plan": {
        "state": "active",
        "generation": 1,
        "jeopardy": False,
        "hold_reason": None,
        "cancellation_ref": None,
        "last_applied_revision_ref": None,
        "created_at": "now()",
        "updated_at": "now()",
    },
    "orchestration_plan_item": {
        "state": "pending",
        "depends_on": [],
        "ponr": False,
        "past_ponr": False,
        "attempt": 1,
        "execution_generation": 1,
        "started_execution_generation": None,
        "started_attempt": None,
        "execution_arn": None,
        "execution_name": None,
        "callback_id": None,
        "external_refs": {},
        "jeopardy": False,
        "jeopardy_raised_at": None,
        "due_date": None,
        "resume_state": None,
        "last_error": None,
        "input_values": None,
        "state_changed_at": "now()",
        "created_at": "now()",
        "updated_at": "now()",
    },
    "orchestration_fallout_task": {
        "state": "open",
        "failure_code": None,
        "payload": {},
        "last_action": None,
        "action_comment": None,
        "resolved_at": None,
        "created_at": "now()",
        "updated_at": "now()",
    },
    # add-capability-registry (migration 0026): mirrors the orchestration_
    # manual_task DDL defaults for paths that omit DDL-defaulted columns —
    # ``state`` open, ``characteristics`` [], nullable completion fields,
    # server timestamps and a generated uuid id.
    "orchestration_manual_task": {
        "id": "uuid()",
        "state": "open",
        "characteristics": [],
        "completed_at": None,
        "completed_by": None,
        "created_at": "now()",
        "updated_at": "now()",
    },
    "orchestration_plan_revision": {"created_at": "now()"},
    "orchestration_order_status": {
        "jeopardy": False,
        "items_total": 0,
        "items_completed": 0,
        "items_running": 0,
        "items_pending": 0,
        "items_failed": 0,
        "last_signal": None,
        "last_reported_at": None,
        "updated_at": "now()",
    },
    "orchestration_outbox": {"published_at": None, "created_at": "now()"},
    # add-entity-audit-trail: the audit INSERT (galaxy_common.audit.AuditWriter)
    # omits ``id`` (server-generated uuid) and ``recorded_at`` (server clock);
    # the fake applies the DDL defaults so read-your-write stays faithful.
    "orchestration_audit_record": {"id": "uuid()", "recorded_at": "now()"},
}


def _apply_defaults(table: str, row: dict[str, Any]) -> dict[str, Any]:
    for col, default in _DEFAULTS.get(table, {}).items():
        if col not in row:
            if default == "now()":
                row[col] = datetime.now(UTC)
            elif default == "uuid()":
                import uuid as _uuid

                row[col] = str(_uuid.uuid4())
            else:
                row[col] = copy.deepcopy(default)  # mutable jsonb defaults
    return row


def _split_cols(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_literal(expr: str) -> Any:
    expr = expr.strip()
    if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
        return expr[1:-1]
    if expr.lower() == "now()":
        return datetime.now(UTC)
    if expr.upper() == "NULL":
        # SQL ``NULL`` literal → Python ``None`` (real DSQL stores it as NULL;
        # without this the SET would store the string ``'NULL'`` and an
        # ``IS NULL`` guard would never match it).
        return None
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
        #: (SQL fragment, remaining raises or None for every time) — the OCC
        #: conflict hook (raises a retryable ``SerializationFailure``).
        self._conflict_on: tuple[str, int | None] | None = None
        self._unique_violation_on: str | None = None  # SQL fragment → UniqueViolation

    # -- test hooks ---------------------------------------------------------
    def fail_with_conflict(self, fragment: str, *, times: int | None = None) -> None:
        """Raise a retryable serialization conflict (SQLSTATE 40001) on
        matching statements — ``times`` bounds the raises (None: every time)."""
        self._conflict_on = (fragment, times)

    def violate_unique(self, fragment: str) -> None:
        """Raise ``psycopg.errors.UniqueViolation`` on matching statements."""
        self._unique_violation_on = fragment

    # -- transaction context manager -------------------------------------
    def transaction(self) -> _Txn:
        return _Txn(self)

    # -- execute ----------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> _Result:
        self.executed.append((sql, tuple(params) if params is not None else None))
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("DSQL unavailable")
        if self._conflict_on and self._conflict_on[0] in sql:
            fragment, times = self._conflict_on
            if times is not None:
                self._conflict_on = (fragment, times - 1) if times > 1 else None
            import psycopg

            raise psycopg.errors.SerializationFailure("serialization conflict")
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

        conflict_col = match.group("conf")
        if conflict_col is None:
            self.tables.setdefault(table, []).append(_apply_defaults(table, row))
            return _Result([])

        # ON CONFLICT (pk) DO UPDATE SET col = EXCLUDED.col, … = now()
        rows = self.tables.setdefault(table, [])
        existing = next(
            (r for r in rows if str(r.get(conflict_col)) == str(row.get(conflict_col))),
            None,
        )
        if existing is None:
            rows.append(_apply_defaults(table, row))
            return _Result([])
        for part in match.group("sets").split(","):
            part = part.strip()
            m = re.match(r"(\w+)\s*=\s*(.+)", part)
            if not m:
                continue
            col, expr = m.group(1), m.group(2).strip()
            excluded = re.fullmatch(r"EXCLUDED\.(\w+)", expr, re.IGNORECASE)
            if excluded:
                existing[col] = row.get(excluded.group(1))
            else:
                existing[col] = _parse_literal(expr)
        return _Result([])

    def _select(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        rows = [dict(row) for row in self.tables.get(table, [])]
        idx = 0  # param cursor (WHERE first, then LIMIT/OFFSET)

        where = match.group("where")
        if where:
            rows, idx = _apply_where(rows, where, params)

        # Multi-key ORDER BY: the least-significant key sorts first so the
        # stable sort preserves the earlier keys' ordering.
        for col, reverse in reversed(_parse_order_by(match.string)):
            rows.sort(key=lambda row, c=col: _sort_key(row.get(c)), reverse=reverse)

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
        or_assignments: list[tuple[str, Any]] = []
        set_param_count = 0
        for part in set_clause.split(","):
            part = part.strip()
            if not part:
                continue
            or_match = _OR_SET_RE.match(part)
            if or_match:
                # ``col = col OR %s`` — the monotonic true-only guard form.
                col = or_match.group("col")
                value = params[set_param_count]
                set_param_count += 1
                or_assignments.append((col, value))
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
                for col, value in or_assignments:
                    row[col] = bool(row.get(col)) or bool(value)
                for col, value in assignments:
                    row[col] = value
        return _Result([], rowcount=len(live))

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
