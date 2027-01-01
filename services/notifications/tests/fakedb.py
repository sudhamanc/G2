"""In-memory DSQL fake for the notifications tests (test-only).

Adapted from the project-management ``fakedb`` (the delivered pattern) with
the extensions this component's SQL vocabulary needs:

- **unique-constraint enforcement** — the three unique indexes
  (``uq_notification_rule_name``, ``uq_notification_source_recipient_channel``,
  ``uq_checkpoint_task_category_due``) raise ``psycopg.errors.UniqueViolation``
  on a colliding insert (the authoritative dedup + the natural key + the
  once-per-due-date guarantee);
- **``INSERT ... ON CONFLICT (name) DO NOTHING``** (the seed ensure path);
- **DELETE** — the checkpoint retirement and the bounded retention loops;
- **date comparisons** (the checkpoint ``due_date`` key);
- **``col IN (%s, …)``** WHERE conditions (the batched attempt fetch — RC-N4).

Understands the fixed SQL vocabulary the repository issues (INSERT / SELECT
with WHERE / ORDER BY (ASC|DESC) / LIMIT / OFFSET / COUNT / UPDATE with
``now()`` literals / DELETE) so handler tests run with real read-your-write
semantics and no AWS. Rows are stored as dicts and projected to positional
tuples in the SELECT's column order (the repository maps rows positionally,
as psycopg does).

This is a test helper, not shipped surface. Comparison normalises values with
``str()`` so a ``uuid.UUID`` path id matches a stored uuid and a text sub
matches a text column.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

#: The jsonb columns of this schema. psycopg deserializes jsonb to Python
#: objects on read, so the fake parses the JSON string on write — a SELECT
#: then returns a dict/list, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset(
    {
        "event_types",
        "payload_filter",
        "channels",
        "recipient_specifiers",
        "payload",
    }
)

#: The unique constraints (table → the column tuple). A colliding insert
#: raises ``psycopg.errors.UniqueViolation`` (the real DSQL behaviour).
_UNIQUE_CONSTRAINTS: dict[str, tuple[tuple[str, ...], ...]] = {
    "notification_rule": (("name",),),
    "notification": (("source_event_id", "recipient_user_id", "channel"),),
    "deadline_sweep_checkpoint": (("task_id", "category", "due_date"),),
    # add-user-groups (task 2.5): the four identity user-group tables.
    "identity_user_group": (("name_normalized",),),
    "identity_user_group_admin": (("group_id", "user_id"),),
    "identity_user_group_member": (("group_id", "user_id"),),
    "identity_user_group_customer": (("group_id", "customer_key"),),
}

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)"
    r"(?:\s*ON CONFLICT\s*\((?P<conflict>\w+)\)\s*DO NOTHING)?",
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
_UPDATE_RE = re.compile(
    r"UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DELETE_RE = re.compile(
    r"DELETE\s+FROM\s+(?P<table>\w+)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_RETENTION_DELETE_RE = re.compile(
    r"DELETE\s+FROM\s+(?P<table>\w+)\s+WHERE\s+created_at\s*<\s*%s\s+"
    r"AND\s+id\s+IN\s*\(SELECT\s+id\s+FROM\s+(?P=table)\s+"
    r"WHERE\s+created_at\s*<\s*%s\s+LIMIT\s+%s\)",
    re.IGNORECASE | re.DOTALL,
)
#: One WHERE condition: ``col op %s`` (op in ``= >= <= > <``),
#: ``col op 'literal'`` or ``col IS [NOT] NULL``.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)\s*(?:(?:(?P<op>>=|<=|<>|=|>|<)\s*"
    r"(?:%s|'(?P<literal>[^']*)'))"
    r"|IS\s+(?P<not>NOT\s+)?NULL)",
    re.IGNORECASE,
)
#: One WHERE condition may also be ``col IN (%s, %s, …)`` — the batched
#: attempt fetch (RC-N4): one bound placeholder per id.
_IN_COND_RE = re.compile(
    r"(?P<col>\w+)\s+IN\s*\(\s*%s(?:\s*,\s*%s)*\s*\)",
    re.IGNORECASE,
)


def _as_datetime(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def _as_date(value: Any) -> Any:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return value
    return value


def _compare(row_value: Any, op: str, param: Any) -> bool:
    if op == "=":
        # Date-aware equality (the checkpoint due_date key).
        if isinstance(_as_date(row_value), date) and isinstance(_as_date(param), date):
            return _as_date(row_value) == _as_date(param)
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
    if isinstance(parsed, date):
        return (1, parsed.toordinal())
    return (0, str(value))


def _match_single(
    row: dict[str, Any], condition: str, params: tuple[Any, ...], idx: int
) -> tuple[bool, int]:
    """Evaluate one simple condition (``col op %s`` / ``col op 'literal'`` /
    ``col IS [NOT] NULL`` / ``col IN (%s, …)``) against a row; returns the
    match and the advanced param cursor."""
    in_match = _IN_COND_RE.fullmatch(condition.strip())
    if in_match:
        count = condition.count("%s")
        values = {str(value) for value in params[idx : idx + count]}
        return str(row.get(in_match.group("col"))) in values, idx + count
    match = _WHERE_COND_RE.search(condition)
    assert match, f"FakeDSQL: unsupported WHERE condition {condition!r}"
    col = match.group("col")
    if match.group("op") is None:
        # IS [NOT] NULL — consumes no parameter.
        is_null = match.group("not") is None
        value = row.get(col)
        return (value is None if is_null else value is not None), idx
    op = match.group("op")
    if match.group("literal") is not None:
        # A quoted string literal (``channel = 'in-app'``) — no parameter.
        return _compare(row.get(col), op, match.group("literal")), idx
    value = params[idx]
    idx += 1
    return _compare(row.get(col), op, value), idx


def _apply_where(
    rows: list[dict[str, Any]], where: str, params: tuple[Any, ...]
) -> tuple[list[dict[str, Any]], int]:
    """Apply an AND-joined WHERE clause; returns the rows and the param
    cursor."""
    idx = 0
    for condition in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
        stripped = condition.strip()
        if stripped.startswith("(") and stripped.endswith(")"):
            stripped = stripped[1:-1].strip()
        start = idx
        idx += stripped.count("%s")
        rows = [row for row in rows if _match_single(row, stripped, params, start)[0]]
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
    """psycopg-cursor stand-in: ``fetchall()`` and ``rowcount``."""

    def __init__(
        self, rows: list[tuple[Any, ...]], rowcount: int | None = None
    ) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeDSQL:
    """Stateful in-memory DSQL connection (see module docstring)."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self._fail_on: str | None = None  # SQL fragment that raises (test hook)

    def fail_on(self, fragment: str | None) -> None:
        """Arm the outage hook: the first statement containing ``fragment``
        raises (a simulated DSQL outage)."""
        self._fail_on = fragment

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

        identity = self._identity_read(body, params)
        if identity is not None:
            return identity

        count = _COUNT_RE.match(body)
        if count:
            table = count.group("table")
            rows = [dict(row) for row in self.tables.get(table, [])]
            where = count.group("where")
            if where:
                rows, _ = _apply_where(rows, where, params)
            return _Result([(len(rows),)])

        retention = _RETENTION_DELETE_RE.match(body)
        if retention:
            return self._retention_delete(retention, params)

        delete = _DELETE_RE.match(body)
        if delete:
            return self._delete(delete, params)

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
    def _check_unique(self, table: str, row: dict[str, Any]) -> None:
        """Enforce the table's unique constraints (the real DSQL raises
        ``UniqueViolation`` — SQLSTATE 23505)."""
        import psycopg.errors

        for columns in _UNIQUE_CONSTRAINTS.get(table, ()):
            for existing in self.tables.get(table, []):
                if all(str(existing.get(col)) == str(row.get(col)) for col in columns):
                    raise psycopg.errors.UniqueViolation(
                        f'duplicate key value violates unique constraint "{table}"'
                    )

    def _insert(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        cols = _split_cols(match.group("cols"))
        value_exprs = [v.strip() for v in match.group("ph").split(",")]
        row: dict[str, Any] = {}
        param_idx = 0
        for col, expr in zip(cols, value_exprs, strict=True):
            expr = expr.strip()
            if expr == "%s" or expr.startswith("%s::"):
                # ``%s`` or a cast form (``%s::jsonb``) — a bound parameter.
                value = params[param_idx]
                if col in _JSONB_COLUMNS and isinstance(value, str):
                    value = json.loads(value)
                row[col] = value
                param_idx += 1
            else:
                row[col] = _parse_literal(expr)
        # Fill the server defaults the real DSQL applies (gen_random_uuid,
        # now()) so the positional projections see them.
        if "id" not in row:
            row["id"] = str(uuid.uuid4())
        if table == "notification_rule":
            row.setdefault("enabled", True)
            row.setdefault("created_at", datetime.now(UTC))
            row.setdefault("updated_at", datetime.now(UTC))
        if table == "notification":
            row.setdefault("state", "unread")
            row.setdefault("created_at", datetime.now(UTC))
            row.setdefault("updated_at", datetime.now(UTC))
        if table == "deadline_sweep_checkpoint":
            row.setdefault("notified_at", datetime.now(UTC))
        if table == "notification_unresolved_resolution":
            row.setdefault("created_at", datetime.now(UTC))
        if table == "notification_delivery_attempt":
            row.setdefault("created_at", datetime.now(UTC))
        if table == "notification_outbox":
            row.setdefault("created_at", datetime.now(UTC))

        conflict_col = match.group("conflict")
        if conflict_col:
            # ON CONFLICT (col) DO NOTHING — a collision is a no-op.
            for existing in self.tables.get(table, []):
                if str(existing.get(conflict_col)) == str(row.get(conflict_col)):
                    return _Result([], rowcount=0)
        self._check_unique(table, row)
        self.tables.setdefault(table, []).append(row)
        return _Result([], rowcount=1)

    def _select(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        rows = [dict(row) for row in self.tables.get(table, [])]
        idx = 0  # param cursor (WHERE first, then LIMIT/OFFSET)

        where = match.group("where")
        if where:
            rows, idx = _apply_where(rows, where, params)

        order = match.group("order")
        if order:
            for term in reversed([t.strip() for t in order.split(",") if t.strip()]):
                parts = term.split()
                col = parts[0]
                reverse = len(parts) > 1 and parts[1].upper() == "DESC"
                rows.sort(key=lambda row: _sort_key(row.get(col)), reverse=reverse)

        cols = _split_cols(match.group("cols").strip())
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

        # Parse the SET assignments FIRST — they consume the leading params,
        # so the WHERE clause's params start after them.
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

        where_params = params[set_param_count:]
        live, _ = _apply_where([dict(r) for r in rows], where_clause, where_params)
        live_keys = {tuple(sorted((k, str(v)) for k, v in row.items())) for row in live}

        updated = 0
        for row in rows:
            row_snapshot = tuple(sorted((k, str(v)) for k, v in row.items()))
            if row_snapshot in live_keys:
                for col, value in assignments:
                    row[col] = value
                updated += 1
        return _Result([], rowcount=updated)

    def _delete(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        rows = self.tables.get(table, [])
        live, _ = _apply_where([dict(r) for r in rows], match.group("where"), params)
        live_keys = {tuple(sorted((k, str(v)) for k, v in row.items())) for row in live}
        kept = [
            row
            for row in rows
            if tuple(sorted((k, str(v)) for k, v in row.items())) not in live_keys
        ]
        deleted = len(rows) - len(kept)
        self.tables[table] = kept
        return _Result([], rowcount=deleted)

    def _retention_delete(
        self, match: re.Match[str], params: tuple[Any, ...]
    ) -> _Result:
        """The bounded retention DELETE: ``created_at < %s AND id IN
        (SELECT id ... WHERE created_at < %s LIMIT %s)``."""
        table = match.group("table")
        cutoff, _cutoff2, limit = params[0], params[1], params[2]
        rows = self.tables.get(table, [])
        old = [
            row
            for row in rows
            if isinstance(row.get("created_at"), datetime)
            and row["created_at"] < cutoff
        ]
        # Deterministic order: oldest first (the real DELETE's row order is
        # unspecified; the loop terminates at 0 either way).
        old.sort(key=lambda row: _sort_key(row.get("created_at")))
        doomed = {str(row.get("id")) for row in old[:limit]}
        kept = [row for row in rows if str(row.get("id")) not in doomed]
        deleted = len(rows) - len(kept)
        self.tables[table] = kept
        return _Result([], rowcount=deleted)

    # -- identity-directory reads (add-user-groups, task 2.5) -------------
    def _identity_read(self, body: str, params: tuple[Any, ...]) -> _Result | None:
        """Answer the effective-coverage reads ``galaxy_common.directory``
        issues: direct assignments ∪ group-covered customers (``UNION ALL`` +
        ``JOIN``), the ``ANY(%s)`` union for a program manager's supervised
        PMs, ``covers_customer`` and the administered-group ids."""
        if "identity_user_group_admin" in body:
            user_id = str(params[0])
            rows = self.tables.get("identity_user_group_admin", [])
            return _Result(
                [
                    (row.get("group_id"),)
                    for row in rows
                    if str(row.get("user_id")) == user_id
                ]
            )
        if (
            "identity_user_group_member" not in body
            or "identity_user_group_customer" not in body
        ):
            return None
        if "LIMIT 1" in body:
            # covers_customer: (user, customer, user, customer).
            user_id, customer_key, user_id_2, customer_key_2 = params
            if self._covers_direct(str(user_id), str(customer_key)) or (
                self._covers_group(str(user_id_2), str(customer_key_2))
            ):
                return _Result([(1,)])
            return _Result([])
        if "ANY(%s)" in body:
            member_ids = {str(value) for value in params[0]}
            return _Result(self._coverage_rows(member_ids))
        return _Result(self._coverage_rows({str(params[0])}))

    def _coverage_rows(self, user_ids: set[str]) -> list[tuple[Any, ...]]:
        """Direct ``customer_key`` rows followed by the group-covered rows
        (``identity_user_group_member`` ⋈ ``identity_user_group_customer``),
        in the ``UNION ALL`` order (duplicates kept; ``directory`` dedupes)."""
        rows: list[tuple[Any, ...]] = []
        for assignment in self.tables.get("identity_customer_assignment", []):
            if str(assignment.get("user_id")) in user_ids:
                rows.append((assignment.get("customer_key"),))
        membership_groups = [
            str(member.get("group_id"))
            for member in self.tables.get("identity_user_group_member", [])
            if str(member.get("user_id")) in user_ids
        ]
        customers = self.tables.get("identity_user_group_customer", [])
        for group_id in membership_groups:
            for customer in customers:
                if str(customer.get("group_id")) == group_id:
                    rows.append((customer.get("customer_key"),))
        return rows

    def _covers_direct(self, user_id: str, customer_key: str) -> bool:
        return any(
            str(row.get("user_id")) == user_id
            and str(row.get("customer_key")) == customer_key
            for row in self.tables.get("identity_customer_assignment", [])
        )

    def _covers_group(self, user_id: str, customer_key: str) -> bool:
        group_ids = {
            str(member.get("group_id"))
            for member in self.tables.get("identity_user_group_member", [])
            if str(member.get("user_id")) == user_id
        }
        return any(
            str(row.get("group_id")) in group_ids
            and str(row.get("customer_key")) == customer_key
            for row in self.tables.get("identity_user_group_customer", [])
        )

    # -- test helpers -----------------------------------------------------
    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

    def seed_group(self, group_id: str, *, name: str | None = None) -> None:
        """Seed an ``identity_user_group`` parent row (test setup)."""
        display = name or f"Group {group_id}"
        groups = self.tables.setdefault("identity_user_group", [])
        if any(str(row.get("id")) == str(group_id) for row in groups):
            return
        now = datetime.now(UTC)
        groups.append(
            {
                "id": group_id,
                "name": display,
                "name_normalized": display.casefold(),
                "created_at": now,
                "updated_at": now,
            }
        )

    def seed_group_admin(self, group_id: str, user_id: str) -> None:
        """Seed an ``identity_user_group_admin`` row (group-admin authority)."""
        self.seed_group(group_id)
        self.tables.setdefault("identity_user_group_admin", []).append(
            {
                "id": str(uuid.uuid4()),
                "group_id": group_id,
                "user_id": user_id,
                "created_at": datetime.now(UTC),
            }
        )

    def seed_group_membership(self, group_id: str, user_id: str) -> None:
        """Seed an ``identity_user_group_member`` row (the user joins group)."""
        self.seed_group(group_id)
        self.tables.setdefault("identity_user_group_member", []).append(
            {
                "id": str(uuid.uuid4()),
                "group_id": group_id,
                "user_id": user_id,
                "added_at": datetime.now(UTC),
            }
        )

    def seed_group_customers(self, group_id: str, customer_keys: Sequence[str]) -> None:
        """Seed the group's ``identity_user_group_customer`` rows."""
        self.seed_group(group_id)
        rows = self.tables.setdefault("identity_user_group_customer", [])
        for customer_key in customer_keys:
            rows.append(
                {
                    "id": str(uuid.uuid4()),
                    "group_id": group_id,
                    "customer_key": customer_key,
                    "added_at": datetime.now(UTC),
                }
            )

    def seed_customer_assignment(self, user_id: str, customer_key: str) -> None:
        """Seed a direct ``identity_customer_assignment`` row."""
        self.tables.setdefault("identity_customer_assignment", []).append(
            {"user_id": user_id, "customer_key": customer_key}
        )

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
        self._snapshot = copy.deepcopy(self._conn.tables)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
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


def test_fakedb_group_coverage_resolves_through_shared_directory() -> None:
    """Self-test (add-user-groups, task 2.5): the directory fake answers the
    shared effective-coverage resolution (direct assignments ∪ group-covered
    customers) as ``galaxy_common.directory`` issues it."""
    from typing import cast

    from galaxy_common import directory
    from galaxy_common.db import ConnectionProvider

    conn = FakeDSQL()
    conn.seed_customer_assignment("pm-1", "customer-a")
    conn.seed_group("g-1", name="Connectivity PMs")
    conn.seed_group_membership("g-1", "pm-1")
    conn.seed_group_customers("g-1", ["customer-b"])
    provider = cast(ConnectionProvider, FakeDSQLProvider(conn))

    assigned, supervised = directory.customer_scope(
        "pm-1", ("customerProjectManager",), provider=provider
    )
    assert assigned == ["customer-a", "customer-b"]
    assert supervised == []
    assert directory.covers_customer("pm-1", "customer-b", provider=provider)
    assert not directory.covers_customer("pm-2", "customer-b", provider=provider)
    assert directory.customers_for_users(["pm-1", "pm-2"], provider=provider) == [
        "customer-a",
        "customer-b",
    ]
    conn.seed_group_admin("g-1", "admin-1")
    assert directory.administered_group_ids("admin-1", provider=provider) == ["g-1"]
