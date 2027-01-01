"""In-memory DSQL fake for the party-account handler tests (test-only).

Understands the fixed SQL vocabulary the repository issues (INSERT / SELECT
with WHERE / ORDER BY (ASC|DESC) / LIMIT / OFFSET / COUNT / UPDATE with
``now()`` literals / ``= ANY(%s)`` / ``IS [NOT] NULL``) so handler tests run
with real read-your-write semantics and no AWS. Rows are stored as dicts and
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
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

#: The jsonb columns of this schema. psycopg deserializes jsonb to Python
#: objects on read, so the fake parses the JSON string on write — a SELECT then
#: returns a dict, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset({"attributes", "counts", "payload"})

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
_UPDATE_RE = re.compile(
    r"UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: One WHERE condition: ``col op %s`` (op in ``= >= <= > <``, ``= ANY(%s)``)
#: or ``col IS [NOT] NULL``. Conditions are joined with AND by the callers; the
#: fake applies them in order.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)\s*(?:(?P<op>>=|<=|<>|=|>|<)\s*(?:ANY\s*\(\s*%s\s*\)|%s)"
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
        # The lost-race hook (test-4): (SQL fragment, winner table, winner rows).
        self._race_once: tuple[str, str, list[dict[str, Any]]] | None = None
        # Winner rows held pending while the racing transaction aborts; they
        # are applied when that transaction rolls back (the concurrent
        # committer's row survives our rollback — the retry's SELECT finds it).
        self._race_pending: tuple[str, list[dict[str, Any]]] | None = None

    def arm_race_once(
        self,
        sql_fragment: str,
        *,
        winner_table: str,
        winner_rows: list[dict[str, Any]],
    ) -> None:
        """Arm the lost-race simulation (test-4): the **first** statement
        matching ``sql_fragment`` raises ``UniqueViolation`` (the transaction
        aborts), and ``winner_rows`` are held pending — applied when the
        aborted transaction rolls back, simulating the concurrent committer
        whose row the retried batch's SELECT must find (design §2)."""
        self._race_once = (sql_fragment, winner_table, copy.deepcopy(winner_rows))

    def _apply_pending_race(self) -> None:
        if self._race_pending is not None:
            table, rows = self._race_pending
            self._race_pending = None
            self.tables.setdefault(table, []).extend(copy.deepcopy(rows))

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

        if self._race_once and self._race_once[0] in sql:
            fragment, winner_table, winner_rows = self._race_once
            self._race_once = None  # fire once — the race is transient
            self._race_pending = (winner_table, winner_rows)
            import psycopg

            raise psycopg.errors.UniqueViolation(
                f'duplicate key value violates unique constraint "{fragment}"'
            )

        if self._unique_violation_on and self._unique_violation_on in sql:
            import psycopg

            raise psycopg.errors.UniqueViolation(
                f'duplicate key value violates unique constraint "{self._unique_violation_on}"'
            )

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
            # Multi-key ORDER BY (CR-6 tie-breakers): stable sort applied
            # from the least significant key to the most significant.
            for term in reversed([t.strip() for t in order.split(",") if t.strip()]):
                parts = term.split()
                col = parts[0]
                reverse = len(parts) > 1 and parts[1].upper() == "DESC"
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
            # The lost-race simulation (test-4): the concurrent committer's
            # row was committed while our transaction aborted — it survives
            # the rollback and the retry's SELECT finds it.
            self._conn._apply_pending_race()


class FakeDSQLProvider:
    """ConnectionProvider returning one fixed :class:`FakeDSQL` connection."""

    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


def test_fakedb_group_coverage_resolves_through_shared_directory() -> None:
    """Self-test (add-user-groups, task 2.5): the fake answers the shared
    effective-coverage resolution (direct assignments ∪ group-covered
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
