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
import uuid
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
_DELETE_RE = re.compile(
    r"DELETE\s+FROM\s+(?P<table>\w+)\s+WHERE\s+(?P<where>.+?)\s*$",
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
#: Top-level ``AND`` separator (used by the parenthesis-depth-aware splitter).
_AND_RE = re.compile(r"\s+AND\s+", re.IGNORECASE)
#: The scoped-collection ``EXISTS`` fragment (task 2.2; design › Data model
#: §3): ``EXISTS (SELECT 1 FROM product_order_customer c WHERE
#: c.product_order_id = product_order.id AND c.customer_key = ANY(%s))``.
#: The fake resolves the outer-table reference from ``c.product_order_id =
#: <table>.id`` and consumes the any-list parameter.
_SCOPED_EXISTS_RE = re.compile(
    r"c\.product_order_id\s*=\s*(?P<table>\w+)\.id", re.IGNORECASE
)
#: Effective customer coverage (add-user-groups, ``galaxy_common.directory``):
#: direct ``identity_customer_assignment`` rows UNION ALL the customers covered
#: by the user groups the user is a member of
#: (``identity_user_group_member`` ⋈ ``identity_user_group_customer``). DSQL
#: allows only ``UNION ALL``; the directory helper deduplicates in Python.
#: Both sides bind the same form — ``%s`` (scalar) or ``ANY(%s)`` (list).
_EFFECTIVE_COVERAGE_RE = re.compile(
    r"SELECT\s+customer_key\s+FROM\s+identity_customer_assignment\s+"
    r"WHERE\s+user_id\s*=\s*(?P<lhs>ANY\s*\(\s*%s\s*\)|%s)\s+"
    r"UNION\s+ALL\s+"
    r"SELECT\s+c\.customer_key\s+FROM\s+identity_user_group_member\s+m\s+"
    r"JOIN\s+identity_user_group_customer\s+c\s+"
    r"ON\s+c\.group_id\s*=\s*m\.group_id\s+"
    r"WHERE\s+m\.user_id\s*=\s*(?P<rhs>ANY\s*\(\s*%s\s*\)|%s)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: ``directory.covers_customer``: the direct-union-group EXISTS check with
#: ``LIMIT 1`` (the fake answers whether any row matches).
_COVERAGE_EXISTS_RE = re.compile(
    r"SELECT\s+1\s+FROM\s+identity_customer_assignment\s+"
    r"WHERE\s+user_id\s*=\s*%s\s+AND\s+customer_key\s*=\s*%s\s+"
    r"UNION\s+ALL\s+"
    r"SELECT\s+1\s+FROM\s+identity_user_group_member\s+m\s+"
    r"JOIN\s+identity_user_group_customer\s+c\s+"
    r"ON\s+c\.group_id\s*=\s*m\.group_id\s+"
    r"WHERE\s+m\.user_id\s*=\s*%s\s+AND\s+c\.customer_key\s*=\s*%s\s+"
    r"LIMIT\s+1\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _split_top_level_and(where: str) -> list[str]:
    """Split an AND-joined WHERE clause on **top-level** ``AND`` only.

    Parentheses (for example the scoped ``EXISTS (… AND …)`` fragment) keep
    their inner ``AND`` intact.
    """
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(where):
        char = where[i]
        if char == "(":
            depth += 1
            i += 1
        elif char == ")":
            depth -= 1
            i += 1
        elif depth == 0:
            match = _AND_RE.match(where, i)
            if match:
                parts.append(where[start:i])
                start = match.end()
                i = match.end()
            else:
                i += 1
        else:
            i += 1
    parts.append(where[start:])
    return [part.strip() for part in parts if part.strip()]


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
    rows: list[dict[str, Any]],
    where: str,
    params: tuple[Any, ...],
    tables: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Apply an AND-joined WHERE clause; returns the rows and the param cursor.

    Splits on top-level ``AND`` only (parenthesis-depth-aware) and recognises
    the scoped ``EXISTS (SELECT 1 FROM product_order_customer …)`` fragment:
    it consumes the ``ANY(%s)`` list parameter and keeps rows whose ``id`` has
    a ``product_order_customer`` row with a key in the list.
    """
    idx = 0
    for condition in _split_top_level_and(where):
        if condition.upper().startswith("EXISTS"):
            assert _SCOPED_EXISTS_RE.search(condition), (
                f"FakeDSQL: unsupported EXISTS condition {condition!r}"
            )
            allowed = {str(item) for item in params[idx]}
            idx += 1
            members = {
                str(row.get("product_order_id"))
                for row in (tables or {}).get("product_order_customer", [])
                if str(row.get("customer_key")) in allowed
            }
            rows = [row for row in rows if str(row.get("id")) in members]
            continue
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
                rows, _ = _apply_where(rows, where, params, tables=self.tables)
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

        delete = _DELETE_RE.match(body)
        if delete:
            return self._delete(delete, params)

        effective = _EFFECTIVE_COVERAGE_RE.match(body)
        if effective:
            return self._effective_coverage(effective, params)

        coverage_exists = _COVERAGE_EXISTS_RE.match(body)
        if coverage_exists:
            return self._coverage_exists(params)

        select = _SELECT_RE.match(body)
        if select:
            return self._select(select, params)

        raise AssertionError(f"FakeDSQL: unrecognised SQL: {sql!r}")

    # -- operations -------------------------------------------------------
    def _effective_coverage(
        self, match: re.Match[str], params: tuple[Any, ...]
    ) -> _Result:
        """Answer the direct ∪ group effective-coverage ``UNION ALL`` query.

        ``identity_customer_assignment`` rows for the user, followed by the
        ``identity_user_group_customer`` keys of every group the user is a
        member of (``identity_user_group_member`` ⋈
        ``identity_user_group_customer``). Order and duplicates match the real
        ``UNION ALL`` — ``galaxy_common.directory`` deduplicates in Python."""
        forms = (match.group("lhs"), match.group("rhs"))
        if ("any" in forms[0].lower()) != ("any" in forms[1].lower()):
            raise AssertionError(
                "FakeDSQL: effective-coverage query mixes %s and ANY(%s)"
            )
        if "any" in forms[0].lower():
            direct_allowed = {str(item) for item in params[0]}
            group_allowed = {str(item) for item in params[1]}

            def matches_direct(user_id: Any) -> bool:
                return str(user_id) in direct_allowed

            def matches_group(user_id: Any) -> bool:
                return str(user_id) in group_allowed
        else:
            direct_expected = str(params[0])
            group_expected = str(params[1])

            def matches_direct(user_id: Any) -> bool:
                return str(user_id) == direct_expected

            def matches_group(user_id: Any) -> bool:
                return str(user_id) == group_expected

        rows = [
            (row.get("customer_key"),)
            for row in self.tables.get("identity_customer_assignment", [])
            if matches_direct(row.get("user_id"))
        ]
        customers_by_group: dict[str, list[Any]] = {}
        for customer in self.tables.get("identity_user_group_customer", []):
            customers_by_group.setdefault(str(customer.get("group_id")), []).append(
                customer.get("customer_key")
            )
        for member in self.tables.get("identity_user_group_member", []):
            if matches_group(member.get("user_id")):
                rows.extend(
                    (key,)
                    for key in customers_by_group.get(str(member.get("group_id")), [])
                )
        return _Result(rows)

    def _coverage_exists(self, params: tuple[Any, ...]) -> _Result:
        """Answer ``directory.covers_customer``: direct assignment OR a group
        the user is a member of covering the customer key (``LIMIT 1``)."""
        user_id, customer_key, group_user_id, group_customer_key = (
            str(value) for value in params
        )
        direct = any(
            str(row.get("user_id")) == user_id
            and str(row.get("customer_key")) == customer_key
            for row in self.tables.get("identity_customer_assignment", [])
        )
        if direct:
            return _Result([(1,)])
        covered = any(
            str(member.get("user_id")) == group_user_id
            and str(member.get("group_id")) == str(customer.get("group_id"))
            and str(customer.get("customer_key")) == group_customer_key
            for member in self.tables.get("identity_user_group_member", [])
            for customer in self.tables.get("identity_user_group_customer", [])
        )
        return _Result([(1,)] if covered else [])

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
        matched, _ = _apply_where(
            candidates, fold_where, fold_params, tables=self.tables
        )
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
            rows, idx = _apply_where(rows, where, params, tables=self.tables)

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
        live, _ = _apply_where(
            [dict(r) for r in rows], where_clause, where_params, tables=self.tables
        )
        live_keys = {tuple(sorted((k, str(v)) for k, v in row.items())) for row in live}

        for row in rows:
            row_snapshot = tuple(sorted((k, str(v)) for k, v in row.items()))
            if row_snapshot in live_keys:
                for col, value in assignments:
                    row[col] = value
        return _Result([])

    def _delete(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        where_clause = match.group("where")
        rows = self.tables.get(table, [])
        matched, _ = _apply_where(
            [dict(r) for r in rows], where_clause, params, tables=self.tables
        )
        matched_keys = {
            tuple(sorted((k, str(v)) for k, v in row.items())) for row in matched
        }
        self.tables[table] = [
            row
            for row in rows
            if tuple(sorted((k, str(v)) for k, v in row.items())) not in matched_keys
        ]
        return _Result([])

    # -- test helpers -----------------------------------------------------
    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

    def seed_customer_assignment(self, user_id: str, customer_key: str) -> None:
        """Seed an ``identity_customer_assignment`` row (decision-time scope)."""
        self.seed(
            "identity_customer_assignment",
            [
                {
                    "id": str(uuid.uuid4()),
                    "user_id": user_id,
                    "customer_key": customer_key,
                    "assigned_at": datetime.now(UTC),
                }
            ],
        )

    def seed_program_assignment(self, pgm: str, pm: str) -> None:
        """Seed an ``identity_program_assignment`` row (supervision)."""
        self.seed(
            "identity_program_assignment",
            [
                {
                    "id": str(uuid.uuid4()),
                    "program_manager_user_id": pgm,
                    "project_manager_user_id": pm,
                    "assigned_at": datetime.now(UTC),
                }
            ],
        )

    def seed_order_customer(
        self, order_id: str, customer_key: str, inherited: bool = False
    ) -> None:
        """Seed a ``product_order_customer`` projection row."""
        self.seed(
            "product_order_customer",
            [
                {
                    "product_order_id": order_id,
                    "customer_key": customer_key,
                    "inherited": inherited,
                    "created_at": datetime.now(UTC),
                }
            ],
        )

    def seed_user_group(self, group_id: str, name: str = "group") -> None:
        """Seed an ``identity_user_group`` row (add-user-groups)."""
        now = datetime.now(UTC)
        self.seed(
            "identity_user_group",
            [
                {
                    "id": group_id,
                    "name": name,
                    "name_normalized": name.strip().casefold(),
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )

    def seed_user_group_admin(self, group_id: str, user_id: str) -> None:
        """Seed an ``identity_user_group_admin`` row (group-admin authority)."""
        self.seed(
            "identity_user_group_admin",
            [
                {
                    "id": str(uuid.uuid4()),
                    "group_id": group_id,
                    "user_id": user_id,
                    "created_at": datetime.now(UTC),
                }
            ],
        )

    def seed_user_group_member(self, group_id: str, user_id: str) -> None:
        """Seed an ``identity_user_group_member`` row (group membership)."""
        self.seed(
            "identity_user_group_member",
            [
                {
                    "id": str(uuid.uuid4()),
                    "group_id": group_id,
                    "user_id": user_id,
                    "added_at": datetime.now(UTC),
                }
            ],
        )

    def seed_user_group_customer(self, group_id: str, customer_key: str) -> None:
        """Seed an ``identity_user_group_customer`` row (covered customer)."""
        self.seed(
            "identity_user_group_customer",
            [
                {
                    "id": str(uuid.uuid4()),
                    "group_id": group_id,
                    "customer_key": customer_key,
                    "added_at": datetime.now(UTC),
                }
            ],
        )

    def remove_user_group_member(self, group_id: str, user_id: str) -> None:
        """Remove the membership rows of ``user_id`` in ``group_id``."""
        self.tables["identity_user_group_member"] = [
            row
            for row in self.tables.get("identity_user_group_member", [])
            if not (
                str(row.get("group_id")) == str(group_id)
                and str(row.get("user_id")) == str(user_id)
            )
        ]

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
