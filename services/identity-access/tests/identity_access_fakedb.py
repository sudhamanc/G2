"""In-memory DSQL fake for the identity-access handler tests (test-only).

Understands the fixed SQL vocabulary the handlers and
``galaxy_common.directory`` issue — INSERT / SELECT / UPDATE / DELETE / COUNT
over the ``identity_*`` tables, with WHERE comparisons (``=``/``<>``/``>=``/
``<=``/``>``/``<`` against ``%s``, a literal or ``= ANY(%s)``), ``IS [NOT]
NULL``, ``[lower(expr)] [NOT] LIKE/ILIKE %s ESCAPE '…'`` over a column or an
expression, aliased columns, ``JOIN … ON``, ``UNION ALL`` (DSQL's only union
form), multi-column ``ORDER BY`` and ``LIMIT``/``OFFSET`` — so handler tests
run with real read-your-write semantics and no AWS. Rows are stored as dicts
and projected to positional tuples in the SELECT's column order (the handlers
map rows positionally, as psycopg does).

SELECT expressions may be literals (the ``'member'``/``'admin'`` kind
discriminator of the group-authority ``UNION ALL`` read), columns (bare or
``alias.col``) or the supported functions ``btrim``/``NULLIF``/``COALESCE``/
``lower`` — enough for the shared display-name expression
``COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)``
that ``galaxy_common.directory.display_names`` projects
(assign-projects-through-user-groups task 1.4). ``seed_user`` seeds an
``identity_user`` row including the nullable recorded ``display_name``.

The fake also carries the four ``identity_user_group*`` tables added by
``add-user-groups`` through its seeding helpers, rolls a transaction back when
the block raises (the delivered DSQL rolls back), and offers two fault
injections for the tests: one simulated OCC serialization conflict
(``sqlstate='40001'``) on a chosen transaction attempt (whole-transaction retry
tests) and one simulated unique-constraint violation (``sqlstate='23505'``)
for the 409 backstop.

This is a test helper, not shipped surface. Comparison normalises values with
``str()`` so a ``uuid.UUID`` path id matches a stored uuid and a text sub
matches a text column.

Self-tests for the fake live at the bottom of this module (the module name
does not match pytest's ``test_*.py`` default, so run them explicitly):
``uv run --directory services/identity-access pytest tests/identity_access_fakedb.py -q``.
"""

from __future__ import annotations

import copy
import re
import unicodedata
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

__all__ = [
    "FakeDSQL",
    "FakeDSQLProvider",
    "SerializationConflict",
    "UniqueViolation",
]

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)",
    re.IGNORECASE | re.DOTALL,
)
#: Alias candidate that cannot swallow a following SQL clause keyword.
_NOT_CLAUSE_KEYWORD = r"(?!(?:WHERE|JOIN|ORDER|LIMIT|OFFSET|UNION|GROUP|HAVING|ON)\b)"
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+(?P<table>\w+)"
    rf"(?:\s+(?:AS\s+)?(?P<alias>{_NOT_CLAUSE_KEYWORD}\w+))?"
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
#: ``UNION ALL`` is the only union form Aurora DSQL supports; the fake splits
#: the statement on it and concatenates the branches in order.
_UNION_ALL_RE = re.compile(r"\s+UNION\s+ALL\s+", re.IGNORECASE)
#: Trailing ``LIMIT <n|%s> [OFFSET <n|%s>]`` — applies to the whole union.
_LIMIT_TAIL_RE = re.compile(
    r"\s+LIMIT\s+(?P<limit>%s|\d+)(?:\s+OFFSET\s+(?P<offset>%s|\d+))?\s*$",
    re.IGNORECASE,
)
_BRANCH_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    rf"(?:\s+(?:AS\s+)?(?P<alias>{_NOT_CLAUSE_KEYWORD}\w+))?"
    r"(?:\s+JOIN\s+(?P<join_table>\w+)"
    rf"(?:\s+(?:AS\s+)?(?P<join_alias>{_NOT_CLAUSE_KEYWORD}\w+))?"
    r"\s+ON\s+(?P<on_left>[\w.]+)\s*=\s*(?P<on_right>[\w.]+))?"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+ORDER\s+BY\s+(?P<order>.+?))?"
    r"\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ORDER_TERM_RE = re.compile(
    r"(?P<col>\w+(?:\.\w+)?)(?:\s+(?P<dir>ASC|DESC))?", re.IGNORECASE
)
#: ``<expr> [NOT] LIKE|ILIKE %s [ESCAPE '<char>']`` — the ``user`` search
#: predicate and the group-name / display-name-expression search predicate.
_LIKE_PRED_RE = re.compile(
    r"^(?P<expr>.+?)\s+(?P<neg>NOT\s+)?(?P<op>I?LIKE)\s+%s"
    r"(?:\s+ESCAPE\s+'(?P<esc>.)')?$",
    re.IGNORECASE | re.DOTALL,
)
#: A supported SQL function call (``btrim``/``NULLIF``/``COALESCE``/``lower``).
_FUNC_CALL_RE = re.compile(r"^(?P<name>[A-Za-z_]\w*)\s*\((?P<args>.*)\)$", re.DOTALL)
#: Trailing ``AS <alias>`` on a SELECT expression.
_AS_ALIAS_RE = re.compile(r"\s+AS\s+(?P<alias>\w+)\s*$", re.IGNORECASE)
#: One WHERE condition: ``col op %s`` / ``col op 'literal'`` / ``col op ANY(%s)``
#: (op in ``= >= <= > < <>``) or ``col IS [NOT] NULL``. ``col`` may carry an
#: alias prefix (``m.user_id``, ``c.customer_key``) from a JOIN query.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+(?:\.\w+)?)\s*"
    r"(?:(?P<op>>=|<=|<>|=|>|<)\s*"
    r"(?:(?P<any>ANY\s*\(\s*%s\s*\))|(?P<ph>%s)|(?P<lit>'(?:[^']|'')*'))"
    r"|IS\s+(?P<not>NOT\s+)?NULL)",
    re.IGNORECASE,
)
#: Migration ``DEFAULT now()`` timestamp columns of the four user-group tables
#: (the fake has no SQL defaults, so an INSERT that omits one gets ``now()``).
_GROUP_TIMESTAMP_DEFAULTS: dict[str, tuple[str, ...]] = {
    "identity_user_group": ("created_at", "updated_at"),
    "identity_user_group_admin": ("created_at",),
    "identity_user_group_member": ("added_at",),
    "identity_user_group_customer": ("added_at",),
}


class SerializationConflict(Exception):
    """Simulated Aurora DSQL OCC serialization conflict — SQLSTATE ``40001``.

    ``galaxy_common.db.transaction`` detects conflicts by the ``sqlstate``
    attribute (never the message) and retries the whole transaction.
    """

    sqlstate = "40001"


class UniqueViolation(Exception):
    """Simulated DSQL unique-constraint violation — SQLSTATE ``23505``."""

    sqlstate = "23505"


def _as_datetime(value: Any) -> Any:
    """Normalise an ISO-8601 string to a datetime for temporal comparison."""
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def _compare(row_value: Any, op: str, param: Any) -> bool:
    """Compare a stored value against a parameter under ``op``.

    Equality is ``str()``-normalised (a uuid path id matches a stored uuid,
    a text sub matches a text column). Temporal comparisons normalise an
    ISO-8601 string to a datetime so a seeded string timestamp compares
    against a datetime parameter (and vice versa).
    """
    if op == "=":
        return str(row_value) == str(param)
    left = _as_datetime(row_value)
    right = _as_datetime(param)
    if op == "<>":
        if isinstance(left, datetime) and isinstance(right, datetime):
            return bool(left != right)
        return str(row_value) != str(param)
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
    return False


def _sort_key(value: Any) -> tuple[int, object]:
    """Sort key: ISO-8601 strings sort chronologically with datetime values
    (the audit trail's ``created_at DESC``); everything else sorts as text."""
    parsed = _as_datetime(value)
    if isinstance(parsed, datetime):
        return (1, parsed.timestamp())
    return (0, str(value))


def _like_match(value: str, pattern: str, escape: str = "\\") -> bool:
    """SQL ``LIKE`` match with an explicit escape character.

    ``%`` matches any run of characters (including none), ``_`` one character;
    the escape character makes the following character literal. Anchored to
    the whole value, matching PostgreSQL ``LIKE`` semantics.
    """
    parts: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == escape and i + 1 < len(pattern):
            parts.append(re.escape(pattern[i + 1]))
            i += 2
        elif char == "%":
            parts.append(".*")
            i += 1
        elif char == "_":
            parts.append(".")
            i += 1
        else:
            parts.append(re.escape(char))
            i += 1
    return re.fullmatch("".join(parts), value, flags=re.DOTALL) is not None


def _like_row_match(
    row: dict[str, Any], expr: str, pattern: str, escape: str, ignore_case: bool
) -> bool:
    """Evaluate one ``LIKE``/``ILIKE`` predicate against a row; NULL never
    matches, and ``ILIKE`` folds both the value and the pattern."""
    value = _eval_expr(row, expr)
    if not isinstance(value, str):
        return False
    if ignore_case:
        value = value.lower()
        pattern = pattern.lower()
    return _like_match(value, pattern, escape)


def _apply_where(
    rows: list[dict[str, Any]], where: str, params: tuple[Any, ...]
) -> tuple[list[dict[str, Any]], int]:
    """Apply an AND-joined WHERE clause; returns the rows and the param cursor."""
    idx = 0
    for condition in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
        condition = _strip_outer_parens(condition)
        like = _LIKE_PRED_RE.fullmatch(condition)
        if like:
            pattern = str(params[idx])
            idx += 1
            escape = like.group("esc") or "\\"
            ignore_case = like.group("op").upper() == "ILIKE"
            negated = like.group("neg") is not None
            expr = like.group("expr").strip()
            rows = [
                row
                for row in rows
                if _like_row_match(row, expr, pattern, escape, ignore_case) != negated
            ]
            continue
        match = _WHERE_COND_RE.search(condition)
        assert match, f"FakeDSQL: unsupported WHERE condition {condition!r}"
        col = match.group("col")
        if match.group("op") is None:
            is_null = match.group("not") is None
            if is_null:
                rows = [row for row in rows if row.get(col) is None]
            else:
                rows = [row for row in rows if row.get(col) is not None]
            continue
        op = match.group("op")
        literal = match.group("lit")
        if literal is not None:
            value: Any = literal[1:-1].replace("''", "'")
            rows = [row for row in rows if _compare(row.get(col), op, value)]
        else:
            value = params[idx]
            idx += 1
            if match.group("any") is not None:
                allowed = {str(item) for item in value}
                rows = [row for row in rows if str(row.get(col)) in allowed]
            else:
                rows = [row for row in rows if _compare(row.get(col), op, value)]
    return rows, idx


def _split_top_level(raw: str) -> list[str]:
    """Split a comma-separated SQL list at paren depth 0 (quote aware), so a
    function expression such as ``COALESCE(a, b, c)`` stays one item."""
    parts: list[str] = []
    depth = 0
    in_quote = False
    start = 0
    for index, char in enumerate(raw):
        if in_quote:
            if char == "'":
                in_quote = False
        elif char == "'":
            in_quote = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(raw[start:index].strip())
            start = index + 1
    tail = raw[start:].strip()
    if tail:
        parts.append(tail)
    return [part for part in parts if part]


def _split_cols(raw: str) -> list[str]:
    return _split_top_level(raw)


def _strip_outer_parens(expr: str) -> str:
    """Remove balanced parentheses that wrap the whole expression."""
    expr = expr.strip()
    while expr.startswith("(") and expr.endswith(")"):
        depth = 0
        in_quote = False
        wraps = True
        for index, char in enumerate(expr):
            if in_quote:
                if char == "'":
                    in_quote = False
            elif char == "'":
                in_quote = True
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(expr) - 1:
                    wraps = False
                    break
        if not wraps:
            break
        expr = expr[1:-1].strip()
    return expr


def _eval_expr(row: dict[str, Any], expr: str) -> Any:
    """Evaluate one SELECT/WHERE expression the fake supports: a literal, a
    column (bare or ``alias.col``) or ``btrim``/``NULLIF``/``COALESCE``/
    ``lower`` over those — enough for the shared display-name expression."""
    expr = expr.strip()
    alias = _AS_ALIAS_RE.search(expr)
    if alias:
        expr = expr[: alias.start()].strip()
    expr = _strip_outer_parens(expr)
    if expr == "1":
        return 1
    if expr.isdigit():
        return int(expr)
    if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
        return expr[1:-1].replace("''", "'")
    call = _FUNC_CALL_RE.match(expr)
    if call:
        name = call.group("name").lower()
        args = [_eval_expr(row, part) for part in _split_top_level(call.group("args"))]
        if name == "btrim":
            return None if not args or args[0] is None else str(args[0]).strip()
        if name == "nullif":
            if len(args) != 2 or args[0] is None:
                return None
            if args[1] is not None and str(args[0]) == str(args[1]):
                return None
            return args[0]
        if name == "coalesce":
            for value in args:
                if value is not None:
                    return value
            return None
        if name == "lower":
            return None if not args or args[0] is None else str(args[0]).lower()
        raise AssertionError(f"FakeDSQL: unsupported SQL function {name!r}")
    return row.get(expr)


def _parse_literal(expr: str) -> Any:
    """Parse a SQL value expression: ``%s`` is a param (handled by callers);
    here we parse the literal forms the handlers use (``'text'``, ``now()``)."""
    expr = expr.strip()
    if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
        return expr[1:-1].replace("''", "'")
    if expr.lower() == "now()":
        return datetime.now(UTC)
    return expr


def _qualify(row: dict[str, Any], table: str, alias: str | None) -> dict[str, Any]:
    """Index one row by bare column, ``table.col`` and ``alias.col``."""
    out: dict[str, Any] = {}
    for col, value in row.items():
        out[col] = value
        out[f"{table}.{col}"] = value
        if alias:
            out[f"{alias}.{col}"] = value
    return out


def _row_key(row: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """A hashable snapshot key identifying one row across a WHERE copy."""
    return tuple(sorted((str(key), str(value)) for key, value in row.items()))


def _project_value(row: dict[str, Any], expr: str) -> Any:
    """Project one SELECT expression (see :func:`_eval_expr`)."""
    return _eval_expr(row, expr)


def _sort_rows(rows: list[dict[str, Any]], order: str) -> None:
    """Sort rows by one or more comma-separated ``col [ASC|DESC]`` terms."""
    terms: list[tuple[str, bool]] = []
    for part in order.split(","):
        term = _ORDER_TERM_RE.fullmatch(part.strip())
        assert term, f"FakeDSQL: unsupported ORDER BY term {part!r}"
        terms.append(
            (term.group("col"), (term.group("dir") or "ASC").upper() == "DESC")
        )
    # Successive stable sorts, last key first — multi-column ORDER BY semantics.
    for col, reverse in reversed(terms):
        rows.sort(key=lambda row: _sort_key(row.get(col)), reverse=reverse)


class _Result:
    """psycopg-cursor stand-in: only ``fetchall()`` is used."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeDSQL:
    """Stateful in-memory DSQL connection (see module docstring)."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "identity_user": [],
            "identity_user_group": [],
            "identity_user_group_admin": [],
            "identity_user_group_member": [],
            "identity_user_group_customer": [],
        }
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self._in_transaction = False
        self._fail_on: str | None = None  # SQL fragment that raises (TM-05 test)
        # OCC conflict injection: one ``sqlstate='40001'`` on a chosen attempt.
        self._attempt = 0
        self._occ_attempt: int | None = None
        self._occ_fired = False
        # Unique-violation injection: one ``sqlstate='23505'`` on a fragment.
        self._unique_violation_on: str | None = None

    # -- transaction context manager -------------------------------------
    def transaction(self) -> _Txn:
        return _Txn(self)

    # -- execute ----------------------------------------------------------
    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> _Result:
        self.executed.append((sql, params))
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("DSQL unavailable")
        if (
            self._in_transaction
            and self._occ_attempt is not None
            and self._attempt == self._occ_attempt
            and not self._occ_fired
        ):
            self._occ_fired = True
            raise SerializationConflict("simulated DSQL OCC conflict (SQLSTATE 40001)")
        if self._unique_violation_on and self._unique_violation_on in sql:
            self._unique_violation_on = None  # once-only fault
            raise UniqueViolation(
                "simulated unique constraint violation (SQLSTATE 23505)"
            )
        body = sql.strip().rstrip(";")
        params = tuple(params) if params is not None else ()

        count = _COUNT_RE.match(body)
        if count:
            return self._count(count, params)

        insert = _INSERT_RE.match(body)
        if insert:
            return self._insert(insert, params)

        update = _UPDATE_RE.match(body)
        if update:
            return self._update(update, params)

        delete = _DELETE_RE.match(body)
        if delete:
            return self._delete(delete, params)

        if body.upper().startswith("SELECT"):
            return self._select(body, params)

        raise AssertionError(f"FakeDSQL: unrecognised SQL: {sql!r}")

    # -- operations -------------------------------------------------------
    def _count(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        rows = [dict(row) for row in self.tables.get(table, [])]
        where = match.group("where")
        if where:
            rows, _ = _apply_where(rows, where, params)
        return _Result([(len(rows),)])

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
        for col in _GROUP_TIMESTAMP_DEFAULTS.get(table, ()):
            if row.get(col) is None:
                row[col] = datetime.now(UTC)
        self.tables.setdefault(table, []).append(row)
        return _Result([])

    def _select(self, body: str, params: tuple[Any, ...]) -> _Result:
        limit_expr: str | None = None
        offset_expr: str | None = None
        tail = _LIMIT_TAIL_RE.search(body)
        if tail:
            limit_expr = tail.group("limit")
            offset_expr = tail.group("offset")
            body = body[: tail.start()]

        rows_out: list[tuple[Any, ...]] = []
        cursor = 0
        for branch in _UNION_ALL_RE.split(body):
            branch_rows, cursor = self._select_branch(branch.strip(), params, cursor)
            rows_out.extend(branch_rows)

        if limit_expr is not None:
            if limit_expr == "%s":
                limit = int(params[cursor])
                cursor += 1
            else:
                limit = int(limit_expr)
            offset = 0
            if offset_expr is not None:
                if offset_expr == "%s":
                    offset = int(params[cursor])
                    cursor += 1
                else:
                    offset = int(offset_expr)
            rows_out = rows_out[offset : offset + limit]
        return _Result(rows_out)

    def _select_branch(
        self, sql: str, params: tuple[Any, ...], start: int
    ) -> tuple[list[tuple[Any, ...]], int]:
        match = _BRANCH_RE.match(sql)
        assert match, f"FakeDSQL: unrecognised SELECT: {sql!r}"
        table = match.group("table")
        alias = match.group("alias")
        combined = [
            _qualify(dict(row), table, alias) for row in self.tables.get(table, [])
        ]

        join_table = match.group("join_table")
        if join_table:
            join_alias = match.group("join_alias")
            on_left = match.group("on_left")
            on_right = match.group("on_right")
            joined = [
                _qualify(dict(row), join_table, join_alias)
                for row in self.tables.get(join_table, [])
            ]
            results: list[dict[str, Any]] = []
            for left in combined:
                for right in joined:
                    merged = dict(left)
                    for key, value in right.items():
                        if key not in merged or "." in key:
                            merged[key] = value
                    if str(merged.get(on_left)) == str(merged.get(on_right)):
                        results.append(merged)
            combined = results

        where = match.group("where")
        cursor = start
        if where:
            combined, consumed = _apply_where(combined, where, params[start:])
            cursor = start + consumed

        order = match.group("order")
        if order:
            _sort_rows(combined, order)

        cols = _split_cols(match.group("cols"))
        projected = [
            tuple(_project_value(row, col) for col in cols) for row in combined
        ]
        return projected, cursor

    def _update(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        set_clause = match.group("sets")
        where_clause = match.group("where")
        rows = self.tables.get(table, [])
        # SET assignments consume the leading params; WHERE starts after them.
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
        where_params = params[param_idx:]
        matched, _ = _apply_where(
            [dict(row) for row in rows], where_clause, where_params
        )
        matched_keys = {_row_key(row) for row in matched}
        for row in rows:
            if _row_key(row) in matched_keys:
                for col, value in assignments:
                    row[col] = value
        return _Result([])

    def _delete(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        where_clause = match.group("where")
        rows = self.tables.get(table, [])
        matched, _ = _apply_where([dict(row) for row in rows], where_clause, params)
        matched_keys = {_row_key(row) for row in matched}
        self.tables[table] = [row for row in rows if _row_key(row) not in matched_keys]
        return _Result([])

    # -- fault injection and test helpers --------------------------------
    def inject_occ_conflict(self, attempt: int = 1) -> None:
        """Raise one ``sqlstate='40001'`` conflict on the chosen transaction
        attempt (1-based, counted from the next ``transaction()`` block).

        The injected conflict fires once, on the first statement of that
        attempt, so ``galaxy_common.db.transaction`` retries the whole
        transaction and the retry sees the clean state."""
        self._attempt = 0
        self._occ_attempt = attempt
        self._occ_fired = False

    def inject_unique_violation(self, fragment: str) -> None:
        """Raise one ``sqlstate='23505'`` violation the next time a statement
        containing ``fragment`` executes (the 409 unique backstop test)."""
        self._unique_violation_on = fragment

    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

    def seed_user(
        self,
        user_id: str,
        *,
        email: str | None = None,
        display_name: str | None = None,
        status: str = "active",
    ) -> uuid.UUID:
        """Seed one ``identity_user`` row — the nullable recorded
        ``display_name`` included — and return its internal row id."""
        row_id = uuid.uuid4()
        now = datetime.now(UTC)
        self.seed(
            "identity_user",
            [
                {
                    "id": row_id,
                    "user_id": user_id,
                    "email": email,
                    "display_name": display_name,
                    "status": status,
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )
        return row_id

    def seed_user_group(
        self,
        name: str,
        *,
        name_normalized: str | None = None,
        admins: Sequence[str] = (),
        members: Sequence[str] = (),
        covered_customers: Sequence[str] = (),
    ) -> uuid.UUID:
        """Seed one ``identity_user_group`` row plus its child rows.

        ``name`` is trimmed like the handler; ``name_normalized`` defaults to
        NFKC + casefold. Returns the new group id."""
        clean = name.strip()
        normalized = (
            name_normalized
            if name_normalized is not None
            else unicodedata.normalize("NFKC", clean).casefold()
        )
        group_id = uuid.uuid4()
        now = datetime.now(UTC)
        self.seed(
            "identity_user_group",
            [
                {
                    "id": group_id,
                    "name": clean,
                    "name_normalized": normalized,
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )
        for user_id in admins:
            self.seed_user_group_admin(group_id, user_id)
        for user_id in members:
            self.seed_user_group_member(group_id, user_id)
        for customer_key in covered_customers:
            self.seed_user_group_customer(group_id, customer_key)
        return group_id

    def seed_user_group_admin(
        self, group_id: uuid.UUID | str, user_id: str
    ) -> uuid.UUID:
        """Seed an ``identity_user_group_admin`` row; returns its id."""
        row_id = uuid.uuid4()
        self.seed(
            "identity_user_group_admin",
            [
                {
                    "id": row_id,
                    "group_id": group_id,
                    "user_id": user_id,
                    "created_at": datetime.now(UTC),
                }
            ],
        )
        return row_id

    def seed_user_group_member(
        self, group_id: uuid.UUID | str, user_id: str
    ) -> uuid.UUID:
        """Seed an ``identity_user_group_member`` row; returns its id."""
        row_id = uuid.uuid4()
        self.seed(
            "identity_user_group_member",
            [
                {
                    "id": row_id,
                    "group_id": group_id,
                    "user_id": user_id,
                    "added_at": datetime.now(UTC),
                }
            ],
        )
        return row_id

    def seed_user_group_customer(
        self, group_id: uuid.UUID | str, customer_key: str
    ) -> uuid.UUID:
        """Seed an ``identity_user_group_customer`` row; returns its id."""
        row_id = uuid.uuid4()
        self.seed(
            "identity_user_group_customer",
            [
                {
                    "id": row_id,
                    "group_id": group_id,
                    "customer_key": customer_key,
                    "added_at": datetime.now(UTC),
                }
            ],
        )
        return row_id

    def sql_for(self, fragment: str) -> list[tuple[str, tuple[Any, ...] | None]]:
        return [entry for entry in self.executed if fragment in entry[0]]


class _Txn:
    """Transaction context manager with DSQL rollback semantics: the tables
    are snapshotted on entry and restored when the block raises, so a failed
    command stores nothing (the real database rolls back). Each entered
    transaction also counts as one retry attempt for OCC fault injection."""

    def __init__(self, conn: FakeDSQL) -> None:
        self._conn = conn
        self._snapshot: dict[str, list[dict[str, Any]]] | None = None

    def __enter__(self) -> None:
        self._conn._in_transaction = True
        self._conn._attempt += 1
        self._snapshot = copy.deepcopy(self._conn.tables)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._conn._in_transaction = False
        if exc_type is not None and self._snapshot is not None:
            self._conn.tables = self._snapshot


class FakeDSQLProvider:
    """ConnectionProvider returning one fixed :class:`FakeDSQL` connection."""

    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


# ---------------------------------------------------------------------------
# Self-tests for the fake itself (task 2.3). The module name does not match
# pytest's ``test_*.py`` default, so they run explicitly:
# ``uv run --directory services/identity-access pytest tests/identity_access_fakedb.py -q``.
# ---------------------------------------------------------------------------


def test_fakedb_seeds_the_four_user_group_tables() -> None:
    conn = FakeDSQL()
    # The four user-group tables exist (empty) before any seeding.
    assert conn.tables["identity_user_group"] == []
    assert conn.tables["identity_user_group_admin"] == []
    assert conn.tables["identity_user_group_member"] == []
    assert conn.tables["identity_user_group_customer"] == []
    group_id = conn.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2", "pm-3"],
        covered_customers=["customer-b"],
    )
    group_rows = conn.tables["identity_user_group"]
    assert group_rows[0]["id"] == group_id
    assert group_rows[0]["name"] == "Connectivity PMs"
    assert group_rows[0]["name_normalized"] == "connectivity pms"
    admin_rows = conn.tables["identity_user_group_admin"]
    assert admin_rows[0]["group_id"] == group_id
    assert admin_rows[0]["user_id"] == "pm-1"
    member_rows = conn.tables["identity_user_group_member"]
    assert {row["user_id"] for row in member_rows} == {"pm-2", "pm-3"}
    assert (
        conn.tables["identity_user_group_customer"][0]["customer_key"] == "customer-b"
    )
    extra_admin = conn.seed_user_group_admin(group_id, "admin-sub")
    assert conn.tables["identity_user_group_admin"][-1]["id"] == extra_admin
    assert conn.seed_user_group_member(group_id, "pm-4") is not None
    assert conn.seed_user_group_customer(group_id, "customer-a") is not None


def test_fakedb_inserts_apply_migration_defaults_for_group_tables() -> None:
    conn = FakeDSQL()
    group_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO identity_user_group (id, name, name_normalized) "
        "VALUES (%s, %s, %s)",
        (group_id, "Connectivity PMs", "connectivity pms"),
    )
    conn.execute(
        "INSERT INTO identity_user_group_admin (id, group_id, user_id) "
        "VALUES (%s, %s, %s)",
        (uuid.uuid4(), group_id, "pm-1"),
    )
    conn.execute(
        "INSERT INTO identity_user_group_member (id, group_id, user_id) "
        "VALUES (%s, %s, %s)",
        (uuid.uuid4(), group_id, "pm-2"),
    )
    conn.execute(
        "INSERT INTO identity_user_group_customer (id, group_id, customer_key) "
        "VALUES (%s, %s, %s)",
        (uuid.uuid4(), group_id, "customer-b"),
    )
    assert conn.tables["identity_user_group"][0]["created_at"] is not None
    assert conn.tables["identity_user_group"][0]["updated_at"] is not None
    assert conn.tables["identity_user_group_admin"][0]["created_at"] is not None
    assert conn.tables["identity_user_group_member"][0]["added_at"] is not None
    assert conn.tables["identity_user_group_customer"][0]["added_at"] is not None


def test_fakedb_resolves_effective_coverage_union_direct_and_group() -> None:
    from galaxy_common import directory

    conn = FakeDSQL()
    conn.seed(
        "identity_customer_assignment",
        [{"id": uuid.uuid4(), "user_id": "pm-1", "customer_key": "customer-a"}],
    )
    conn.seed_user_group(
        "Connectivity PMs",
        members=["pm-1"],
        covered_customers=["customer-b", "customer-a"],
    )
    conn.seed_user_group(
        "Security PMs", members=["pm-1"], covered_customers=["customer-c"]
    )
    provider = FakeDSQLProvider(conn)

    assigned, supervised = directory.customer_scope(
        "pm-1", ("customerProjectManager",), provider=provider
    )
    assert assigned == ["customer-a", "customer-b", "customer-c"]
    assert supervised == []
    assert directory.covers_customer("pm-1", "customer-b", provider=provider) is True
    assert directory.covers_customer("pm-1", "customer-z", provider=provider) is False

    # Being a group admin alone grants no coverage (ADR-0051).
    conn.seed_user_group_admin(
        conn.tables["identity_user_group"][0]["id"], "admin-only"
    )
    assert (
        directory.covers_customer("admin-only", "customer-b", provider=provider)
        is False
    )

    # A program manager unions the effective coverage of the supervised PMs
    # (the ``user_id = ANY(%s)`` branch of the union + join query).
    conn.seed(
        "identity_program_assignment",
        [
            {
                "id": uuid.uuid4(),
                "program_manager_user_id": "pgm-1",
                "project_manager_user_id": "pm-1",
            }
        ],
    )
    pgm_assigned, pgm_supervised = directory.customer_scope(
        "pgm-1", ("programManager",), provider=provider
    )
    assert pgm_assigned == ["customer-a", "customer-b", "customer-c"]
    assert pgm_supervised == ["pm-1"]


def test_fakedb_like_escape_lower_status_and_count() -> None:
    conn = FakeDSQL()
    conn.seed(
        "identity_user",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "u-pct",
                "email": "PM%1@Example.Internal",
                "status": "active",
            },
            {
                "id": uuid.uuid4(),
                "user_id": "u-any",
                "email": "pmx1@example.internal",
                "status": "active",
            },
            {
                "id": uuid.uuid4(),
                "user_id": "u-underscore",
                "email": "pm_1@example.internal",
                "status": "active",
            },
            {
                "id": uuid.uuid4(),
                "user_id": "u-backslash",
                "email": "pm\\1@example.internal",
                "status": "disabled",
            },
            {
                "id": uuid.uuid4(),
                "user_id": "u-noemail",
                "email": None,
                "status": "active",
            },
        ],
    )
    sql = (
        "SELECT user_id FROM identity_user "
        "WHERE lower(email) LIKE %s ESCAPE '\\' ORDER BY user_id"
    )

    def ids(pattern: str) -> list[str]:
        rows = conn.execute(sql, (pattern,)).fetchall()
        return [str(row[0]) for row in rows]

    # ``\%``, ``\_`` and ``\\`` match the literal characters, not wildcards.
    assert ids("%pm\\%1@%") == ["u-pct"]
    assert ids("%pm\\_1@%") == ["u-underscore"]
    assert ids("%pm\\\\1@%") == ["u-backslash"]
    # ``lower(email)`` makes the match case-insensitive; NULL email never matches.
    assert "u-noemail" not in ids("%%")

    count_sql = (
        "SELECT COUNT(*) FROM identity_user "
        "WHERE lower(email) LIKE %s ESCAPE '\\' AND status = %s"
    )
    assert conn.execute(count_sql, ("%pm\\%1@%", "active")).fetchall() == [(1,)]
    assert conn.execute(count_sql, ("%pm\\%1@%", "disabled")).fetchall() == [(0,)]

    # A literal in WHERE consumes no parameter.
    literal_sql = (
        "SELECT user_id FROM identity_user WHERE status = 'active' ORDER BY user_id"
    )
    assert [str(row[0]) for row in conn.execute(literal_sql).fetchall()] == [
        "u-any",
        "u-noemail",
        "u-pct",
        "u-underscore",
    ]


def test_fakedb_orders_by_multiple_columns() -> None:
    conn = FakeDSQL()
    conn.seed(
        "identity_user",
        [
            {"user_id": "b", "status": "active"},
            {"user_id": "a", "status": "active"},
            {"user_id": "c", "status": "disabled"},
        ],
    )
    rows = conn.execute(
        "SELECT user_id FROM identity_user ORDER BY status, user_id DESC"
    ).fetchall()
    assert [str(row[0]) for row in rows] == ["b", "a", "c"]


def test_fakedb_any_list_and_administered_groups_read() -> None:
    from galaxy_common import directory

    conn = FakeDSQL()
    g1 = conn.seed_user_group("Connectivity PMs", admins=["group-admin-1"])
    g2 = conn.seed_user_group("Security PMs", admins=["group-admin-1"])
    conn.seed_user_group("Other", admins=["other-admin"])
    provider = FakeDSQLProvider(conn)

    assert directory.administered_group_ids("group-admin-1", provider=provider) == [
        str(g1),
        str(g2),
    ]
    scope = directory.resolve_scope(
        "group-admin-1", (), include_administered_groups=True, provider=provider
    )
    assert scope.administered_groups == [str(g1), str(g2)]
    assert scope.assigned_customers == []

    conn.executed.clear()
    directory.resolve_scope("group-admin-1", (), provider=provider)
    assert conn.sql_for("identity_user_group_admin") == []

    # ``= ANY(%s)`` over a uuid list.
    rows = conn.execute(
        "SELECT id, name FROM identity_user_group WHERE id = ANY(%s) "
        "ORDER BY name_normalized",
        ([g2, g1],),
    ).fetchall()
    assert [row[1] for row in rows] == ["Connectivity PMs", "Security PMs"]


def test_fakedb_injects_one_occ_conflict_on_chosen_attempt() -> None:
    from galaxy_common import db

    conn = FakeDSQL()
    provider = FakeDSQLProvider(conn)
    conn.inject_occ_conflict(attempt=1)
    attempts = 0
    group_id = uuid.uuid4()

    def work(c: Any) -> str:
        nonlocal attempts
        attempts += 1
        c.execute(
            "INSERT INTO identity_user_group (id, name, name_normalized) "
            "VALUES (%s, %s, %s)",
            (group_id, "Connectivity PMs", "connectivity pms"),
        )
        return "done"

    retry = db.RetryPolicy(max_attempts=5, base_delay_s=0.0, max_delay_s=0.0)
    assert db.transaction(work, provider=provider, retry=retry) == "done"
    assert attempts == 2
    assert len(conn.tables["identity_user_group"]) == 1
    assert db.is_retryable(SerializationConflict()) is True


def test_fakedb_search_any_text_list_and_paging() -> None:
    conn = FakeDSQL()
    conn.seed(
        "identity_user",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-1",
                "email": "pm-1@example.internal",
                "status": "active",
            },
            {
                "id": uuid.uuid4(),
                "user_id": "pm-2",
                "email": "pm-2@example.internal",
                "status": "active",
            },
            {
                "id": uuid.uuid4(),
                "user_id": "pm-3",
                "email": "pm-3@example.internal",
                "status": "disabled",
            },
        ],
    )
    # ``ANY(%s)`` over a text list combines with a literal in WHERE.
    any_rows = conn.execute(
        "SELECT user_id FROM identity_user "
        "WHERE user_id = ANY(%s) AND status = 'active' ORDER BY user_id",
        (["pm-3", "pm-1", "ghost"],),
    ).fetchall()
    assert [row[0] for row in any_rows] == ["pm-1"]

    where = "WHERE lower(email) LIKE %s ESCAPE '\\' AND status = %s"
    count_sql = "SELECT COUNT(*) FROM identity_user " + where
    assert conn.execute(count_sql, ("%pm-%", "active")).fetchall() == [(2,)]
    page_sql = (
        "SELECT user_id FROM identity_user " + where + " ORDER BY user_id "
        "LIMIT %s OFFSET %s"
    )
    page = conn.execute(page_sql, ("%pm-%", "active", 1, 1)).fetchall()
    assert [row[0] for row in page] == ["pm-2"]


def test_fakedb_updates_and_deletes_with_and_where() -> None:
    conn = FakeDSQL()
    group_id = conn.seed_user_group(
        "Connectivity PMs", admins=["pm-1"], members=["pm-2"]
    )
    conn.execute(
        "UPDATE identity_user_group SET name = %s, name_normalized = %s, "
        "updated_at = now() WHERE id = %s",
        ("Connectivity PMs Renamed", "connectivity pms renamed", group_id),
    )
    assert conn.tables["identity_user_group"][0]["name"] == "Connectivity PMs Renamed"
    assert (
        conn.tables["identity_user_group"][0]["name_normalized"]
        == "connectivity pms renamed"
    )
    # The rename duplicate check: equality with ``<>`` exclusion.
    duplicate = conn.execute(
        "SELECT id FROM identity_user_group WHERE name_normalized = %s AND id <> %s",
        ("connectivity pms renamed", uuid.UUID(int=0)),
    ).fetchall()
    assert [row[0] for row in duplicate] == [group_id]
    conn.execute(
        "DELETE FROM identity_user_group_admin WHERE group_id = %s AND user_id = %s",
        (group_id, "pm-1"),
    )
    assert conn.tables["identity_user_group_admin"] == []
    conn.execute(
        "DELETE FROM identity_user_group_member WHERE group_id = %s",
        (group_id,),
    )
    assert conn.tables["identity_user_group_member"] == []
    # The retained group row is unchanged by the child deletes.
    assert len(conn.tables["identity_user_group"]) == 1


def test_fakedb_rolls_back_a_failed_transaction() -> None:
    import pytest

    conn = FakeDSQL()
    group_id = uuid.uuid4()
    with pytest.raises(RuntimeError), conn.transaction():
        conn.execute(
            "INSERT INTO identity_user_group (id, name, name_normalized) "
            "VALUES (%s, %s, %s)",
            (group_id, "Connectivity PMs", "connectivity pms"),
        )
        raise RuntimeError("boom")
    assert conn.tables.get("identity_user_group", []) == []


def test_fakedb_injects_unique_violation() -> None:
    import pytest

    conn = FakeDSQL()
    conn.inject_unique_violation("identity_user_group")
    with pytest.raises(Exception) as exc_info:
        conn.execute(
            "INSERT INTO identity_user_group (id, name, name_normalized) "
            "VALUES (%s, %s, %s)",
            (uuid.uuid4(), "Connectivity PMs", "connectivity pms"),
        )
    assert getattr(exc_info.value, "sqlstate", None) == "23505"


# ---------------------------------------------------------------------------
# Self-tests for the directory reads and policy fake extended by
# assign-projects-through-user-groups task 1.4 (design › Test doubles,
# Test design hooks › Directory/policy fakes).
# ---------------------------------------------------------------------------


def _policy_request(
    *,
    principal: dict[str, Any],
    action: str,
    resource: dict[str, Any],
    context: dict[str, Any],
    roles: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build the keyword arguments :meth:`FakePolicyClient.is_authorized` takes
    (mirroring the request shape ``galaxy_common.policy.authorize`` sends)."""
    entities: list[dict[str, Any]] | None = None
    if principal.get("entityType") == "User":
        entities = [
            {
                "identifier": principal,
                "attributes": {
                    "roles": {"set": [{"string": role} for role in roles]},
                    "sub": {"string": principal.get("entityId", "")},
                },
            }
        ]
    return {
        "policy_store_id": "store-test",
        "principal": principal,
        "action": {"actionType": "GalaxyIdentity::Action", "actionId": action},
        "resource": resource,
        "context": context,
        "entities": entities,
    }


def _cedar_set(items: Sequence[str]) -> dict[str, Any]:
    return {"set": [{"string": item} for item in items]}


def test_fakedb_display_names_projection_and_precedence() -> None:
    """``directory.display_names`` projects the shared ``DISPLAY_NAME_SQL``
    expression over ``identity_user u`` (trimmed recorded name → email →
    identifier) and an empty ``ANY(%s)`` list matches no rows."""
    from galaxy_common import directory

    conn = FakeDSQL()
    conn.seed_user("pm-name", email="ignored@example.internal", display_name="  Ann  ")
    conn.seed_user("pm-email", email="ben@example.internal")
    conn.seed_user("pm-blank", email="", display_name="   ")
    conn.seed_user("pm-noemail", email=None)
    provider: Any = FakeDSQLProvider(conn)

    names = directory.display_names(
        ["pm-name", "pm-email", "pm-blank", "pm-noemail", "ghost"], provider=provider
    )
    assert names == {
        "pm-name": "Ann",
        "pm-email": "ben@example.internal",
        "pm-blank": "pm-blank",
        "pm-noemail": "pm-noemail",
    }
    executed = conn.sql_for("AS display_name")
    assert len(executed) == 1
    sql, params = executed[0]
    assert (
        "COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)"
        in sql
    )
    assert params == (["pm-name", "pm-email", "pm-blank", "pm-noemail", "ghost"],)

    # The seed helper records the nullable display_name column.
    assert conn.tables["identity_user"][0]["display_name"] == "  Ann  "

    # An empty input short-circuits with zero queries.
    conn.executed.clear()
    assert directory.display_names([], provider=provider) == {}
    assert conn.executed == []

    # An empty ANY(%s) list matches no rows.
    assert (
        conn.execute(
            "SELECT u.user_id, " + directory.DISPLAY_NAME_SQL + " AS display_name "
            "FROM identity_user u WHERE u.user_id = ANY(%s)",
            ([],),
        ).fetchall()
        == []
    )


def test_fakedb_group_reads_membership_exists_names_and_for_users() -> None:
    """The new directory reads answer: member group ids, group existence (own
    transaction and on the caller's connection), group names, the
    ``group_names_for_users`` join with per-user ordering, and zero queries on
    empty input."""
    from galaxy_common import directory

    conn = FakeDSQL()
    g1 = conn.seed_user_group("Connectivity PMs", admins=["pm-1"], members=["pm-2"])
    g2 = conn.seed_user_group(
        "Field Services", admins=["admin-2"], members=["pm-2", "pm-3"]
    )
    provider: Any = FakeDSQLProvider(conn)

    assert directory.member_group_ids("pm-2", provider=provider) == [str(g1), str(g2)]
    assert directory.target_user_group_ids("pm-3", provider=provider) == [str(g2)]
    assert directory.member_group_ids("nobody", provider=provider) == []

    assert directory.group_exists(str(g1), provider=provider) is True
    assert directory.group_exists(str(uuid.uuid4()), provider=provider) is False
    assert directory.group_exists_in(conn, str(g2)) is True  # type: ignore[arg-type]
    assert directory.group_exists_in(conn, str(uuid.uuid4())) is False  # type: ignore[arg-type]

    assert directory.group_names(
        [str(g2), str(g1), str(uuid.uuid4())], provider=provider
    ) == {
        str(g1): "Connectivity PMs",
        str(g2): "Field Services",
    }
    assert directory.group_names_for_users(
        ["pm-2", "pm-3", "nobody"], provider=provider
    ) == {
        "pm-2": [(str(g1), "Connectivity PMs"), (str(g2), "Field Services")],
        "pm-3": [(str(g2), "Field Services")],
    }

    # Empty input short-circuits with zero queries.
    conn.executed.clear()
    assert directory.group_names([], provider=provider) == {}
    assert directory.group_names_for_users([], provider=provider) == {}
    assert conn.executed == []

    # An empty ANY(%s) list matches no rows.
    assert (
        conn.execute(
            "SELECT id, name FROM identity_user_group WHERE id = ANY(%s)", ([],)
        ).fetchall()
        == []
    )


def test_fakedb_group_authority_scope_is_one_union_all_read() -> None:
    """``group_authority_scope`` projects the literal ``'member'``/``'admin'``
    kind discriminator from one ``UNION ALL`` query into ``(members, admins)``
    in query order (admin-only groups never become memberships)."""
    from galaxy_common import directory

    conn = FakeDSQL()
    g1 = conn.seed_user_group(
        "Connectivity PMs", admins=["pm-1"], members=["pm-1", "pm-2"]
    )
    g2 = conn.seed_user_group("Field Services", admins=["pm-2"], members=["pm-2"])
    provider: Any = FakeDSQLProvider(conn)

    assert directory.group_authority_scope("pm-1", provider=provider) == (
        [str(g1)],
        [str(g1)],
    )
    assert directory.group_authority_scope("pm-2", provider=provider) == (
        [str(g1), str(g2)],
        [str(g2)],
    )
    assert directory.group_authority_scope("nobody", provider=provider) == ([], [])

    executed = conn.sql_for("identity_user_group_admin")
    assert len(executed) == 3
    for sql, _ in executed:
        assert "'member'" in sql and "'admin'" in sql and "UNION ALL" in sql


def test_fakedb_group_name_and_display_name_ilike_search() -> None:
    """The ``ILIKE %s ESCAPE '\\'`` predicate matches a group's name
    case-insensitively with escaped wildcards and matches the display-name
    expression (a labeled user is never matched by its identifier)."""
    from galaxy_common import directory

    conn = FakeDSQL()
    conn.seed_user_group("Connectivity PMs")
    conn.seed_user_group("Field Services")
    conn.seed_user_group("100% Up-time_Ops")
    conn.seed_user("pm-labeled", email="ann@example.internal")
    conn.seed_user("pm-noemail", email=None)

    group_sql = (
        "SELECT id, name FROM identity_user_group g "
        "WHERE g.name ILIKE %s ESCAPE '\\' "
        "ORDER BY g.name_normalized ASC, g.id ASC"
    )

    def group_names(pattern: str) -> list[str]:
        rows = conn.execute(group_sql, (pattern,)).fetchall()
        return [str(row[1]) for row in rows]

    assert group_names("%connectivity%") == ["Connectivity PMs"]
    assert group_names("%FIELD%") == ["Field Services"]
    assert group_names("%" + directory.escape_like("100%") + "%") == [
        "100% Up-time_Ops"
    ]
    assert group_names("%" + directory.escape_like("time_") + "%") == [
        "100% Up-time_Ops"
    ]
    assert group_names("%" + directory.escape_like("up_time") + "%") == []

    user_sql = (
        "SELECT u.user_id FROM identity_user u WHERE ("
        + directory.DISPLAY_NAME_SQL
        + ") ILIKE %s ESCAPE '\\' ORDER BY u.user_id"
    )

    def user_ids(pattern: str) -> list[str]:
        rows = conn.execute(user_sql, (pattern,)).fetchall()
        return [str(row[0]) for row in rows]

    assert user_ids("%ann@%") == ["pm-labeled"]
    assert user_ids("%ANN@%") == ["pm-labeled"]
    # The identifier of a labeled user is not part of its display label.
    assert user_ids("%pm-labeled%") == []
    # A user with neither name nor email is labelled by its identifier.
    assert user_ids("%pm-noemail%") == ["pm-noemail"]


def test_policy_fake_records_group_context_keys_including_empty_member_groups() -> None:
    """The identity-access policy fake records the opt-in group context keys
    (``memberGroups``/``targetUserGroups``/``targetGroup``/``administeredGroups``)
    including an empty ``memberGroups`` set."""
    from conftest import FakePolicyClient

    client = FakePolicyClient(evaluate=True)
    user = {"entityType": "User", "entityId": "pm-2"}

    empty_member = client.is_authorized(
        **_policy_request(
            principal=user,
            action="manageProjectAssignment",
            resource={"entityType": "GroupQueue", "entityId": "g-1"},
            context={
                "memberGroups": _cedar_set([]),
                "targetGroup": {"string": "g-1"},
            },
        )
    )
    assert empty_member.decision == "IMPLICIT_DENY"
    recorded = client.calls[-1]["context"]
    assert recorded["memberGroups"] == {"set": []}
    assert recorded["targetGroup"] == {"string": "g-1"}
    assert "targetUserGroups" not in recorded
    assert "administeredGroups" not in recorded

    client.is_authorized(
        **_policy_request(
            principal=user,
            action="manageProjectAssignment",
            resource={"entityType": "GroupQueue", "entityId": "g-1"},
            context={
                "administeredGroups": _cedar_set(["g-1"]),
                "memberGroups": _cedar_set(["g-1"]),
                "targetUserGroups": _cedar_set(["g-1"]),
                "targetGroup": {"string": "g-1"},
            },
        )
    )
    assert set(client.calls[-1]["context"]) == {
        "administeredGroups",
        "memberGroups",
        "targetUserGroups",
        "targetGroup",
    }


def test_policy_fake_evaluates_group_queue_claim_and_assign_permits() -> None:
    """The fake evaluates the two ``GroupQueue`` assignment permits from the
    recorded context: the claim permit (``memberGroups``) and the group-admin
    assign permit (``administeredGroups`` + ``targetUserGroups``)."""
    from conftest import FakePolicyClient

    client = FakePolicyClient(evaluate=True)
    user = {"entityType": "User", "entityId": "pm-2"}
    group_queue = {"entityType": "GroupQueue", "entityId": "g-1"}

    def decide(
        context: dict[str, Any],
        *,
        principal: dict[str, Any] = user,
        roles: tuple[str, ...] = (),
    ) -> str:
        return client.is_authorized(
            **_policy_request(
                principal=principal,
                action="manageProjectAssignment",
                resource=group_queue,
                context=context,
                roles=roles,
            )
        ).decision

    # Claim permit: memberGroups contains targetGroup (no targetUserGroups).
    assert (
        decide({"memberGroups": _cedar_set(["g-1"]), "targetGroup": {"string": "g-1"}})
        == "ALLOW"
    )
    assert (
        decide({"memberGroups": _cedar_set([]), "targetGroup": {"string": "g-1"}})
        == "IMPLICIT_DENY"
    )
    assert (
        decide({"memberGroups": _cedar_set(["g-2"]), "targetGroup": {"string": "g-1"}})
        == "IMPLICIT_DENY"
    )
    assert decide({"memberGroups": _cedar_set(["g-1"])}) == "IMPLICIT_DENY"
    # A group admin who is not a member is denied by absence of the claim permit.
    assert (
        decide(
            {
                "administeredGroups": _cedar_set(["g-1"]),
                "targetGroup": {"string": "g-1"},
            }
        )
        == "IMPLICIT_DENY"
    )

    # Assign permit: a group admin assigning to a member of the same group.
    assert (
        decide(
            {
                "administeredGroups": _cedar_set(["g-1"]),
                "targetUserGroups": _cedar_set(["g-1"]),
                "targetGroup": {"string": "g-1"},
            }
        )
        == "ALLOW"
    )
    assert (
        decide(
            {
                "administeredGroups": _cedar_set(["g-1"]),
                "targetUserGroups": _cedar_set(["g-2"]),
                "targetGroup": {"string": "g-1"},
            }
        )
        == "IMPLICIT_DENY"
    )
    assert (
        decide(
            {
                "administeredGroups": _cedar_set(["g-2"]),
                "targetUserGroups": _cedar_set(["g-1"]),
                "targetGroup": {"string": "g-1"},
            }
        )
        == "IMPLICIT_DENY"
    )

    # The admin blanket allows any action; a Client principal holds no permit.
    assert decide({}, roles=("admin",)) == "ALLOW"
    assert (
        decide(
            {"memberGroups": _cedar_set(["g-1"]), "targetGroup": {"string": "g-1"}},
            principal={"entityType": "Client", "entityId": "client-m2m"},
        )
        == "IMPLICIT_DENY"
    )


def test_policy_fake_evaluates_group_target_assignment_target_and_group_queue_reads() -> (
    None
):
    """The fake evaluates ``GroupTarget`` (admin only), ``AssignmentTarget``
    (admin of the named group) and the two ``GroupQueue`` read permits, while
    scripted deny and raise still work on demand."""
    from conftest import FakePolicyClient

    client = FakePolicyClient(evaluate=True)
    user = {"entityType": "User", "entityId": "group-admin-sub"}

    def decide(
        action: str,
        resource: dict[str, Any],
        context: dict[str, Any],
        *,
        principal: dict[str, Any] = user,
        roles: tuple[str, ...] = (),
    ) -> str:
        return client.is_authorized(
            **_policy_request(
                principal=principal,
                action=action,
                resource=resource,
                context=context,
                roles=roles,
            )
        ).decision

    # GroupTarget has no permit except adminFullAccess.
    group_target = {"entityType": "GroupTarget", "entityId": "collection"}
    assert decide("manageProjectAssignment", group_target, {}) == "IMPLICIT_DENY"
    assert (
        decide(
            "manageProjectAssignment",
            group_target,
            {
                "administeredGroups": _cedar_set(["g-1"]),
                "targetGroup": {"string": "g-1"},
            },
        )
        == "IMPLICIT_DENY"
    )
    assert (
        decide("manageProjectAssignment", group_target, {}, roles=("admin",)) == "ALLOW"
    )

    # AssignmentTarget: a group admin of the named group (a member is denied).
    assignment_target = {"entityType": "AssignmentTarget", "entityId": "collection"}
    assert (
        decide(
            "readAssignmentTarget",
            assignment_target,
            {
                "administeredGroups": _cedar_set(["g-1"]),
                "targetGroup": {"string": "g-1"},
            },
        )
        == "ALLOW"
    )
    assert (
        decide(
            "readAssignmentTarget",
            assignment_target,
            {
                "administeredGroups": _cedar_set(["g-2"]),
                "targetGroup": {"string": "g-1"},
            },
        )
        == "IMPLICIT_DENY"
    )
    assert (
        decide(
            "readAssignmentTarget",
            assignment_target,
            {"memberGroups": _cedar_set(["g-1"]), "targetGroup": {"string": "g-1"}},
        )
        == "IMPLICIT_DENY"
    )
    assert decide("readAssignmentTarget", assignment_target, {}) == "IMPLICIT_DENY"

    # GroupQueue reads: named group (member or admin) and the collection form.
    group_queue = {"entityType": "GroupQueue", "entityId": "collection"}
    assert (
        decide(
            "readProjectData",
            group_queue,
            {"memberGroups": _cedar_set(["g-1"]), "targetGroup": {"string": "g-1"}},
        )
        == "ALLOW"
    )
    assert (
        decide(
            "readProjectData",
            group_queue,
            {
                "administeredGroups": _cedar_set(["g-1"]),
                "targetGroup": {"string": "g-1"},
            },
        )
        == "ALLOW"
    )
    assert (
        decide(
            "readProjectData",
            group_queue,
            {"memberGroups": _cedar_set(["g-2"]), "targetGroup": {"string": "g-1"}},
        )
        == "IMPLICIT_DENY"
    )
    assert (
        decide(
            "readProjectData",
            group_queue,
            {"memberGroups": _cedar_set(["g-1"])},
        )
        == "ALLOW"
    )
    assert (
        decide(
            "readProjectData",
            group_queue,
            {"administeredGroups": _cedar_set(["g-1"])},
        )
        == "ALLOW"
    )
    assert (
        decide(
            "readProjectData",
            group_queue,
            {"memberGroups": _cedar_set([]), "administeredGroups": _cedar_set([])},
        )
        == "IMPLICIT_DENY"
    )
    assert decide("readProjectData", group_queue, {}) == "IMPLICIT_DENY"

    # Scripted deny and raise still work on demand.
    scripted = FakePolicyClient(decision="EXPLICIT_DENY")
    assert (
        scripted.is_authorized(
            **_policy_request(
                principal=user,
                action="readProjectData",
                resource=group_queue,
                context={},
            )
        ).decision
        == "EXPLICIT_DENY"
    )
    raising = FakePolicyClient(raises=TimeoutError("vp timeout"))
    try:
        raising.is_authorized(
            **_policy_request(
                principal=user,
                action="readProjectData",
                resource=group_queue,
                context={},
            )
        )
    except TimeoutError:
        pass
    else:
        raise AssertionError("raising policy fake must raise")
