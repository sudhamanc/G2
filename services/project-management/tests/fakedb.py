"""In-memory DSQL fake for the project-management tests (test-only).

Adapted from the party-account ``fakedb`` (the delivered pattern) with two
extensions this component's SQL vocabulary needs:

- **string literals in WHERE** (``source = 'orderFeed'`` — the D2
  find-or-create and the guarded milestone update);
- **UPDATE rowcount** (the guarded status transition checks rows_affected).

Understands the fixed SQL vocabulary the repository issues (INSERT / SELECT
with WHERE / ORDER BY (ASC|DESC) / LIMIT / OFFSET / COUNT / UPDATE with
``now()`` literals / ``SET … = NULL`` / ``= ANY(%s)`` / ``IS [NOT] NULL`` /
nested parenthesized AND/OR predicates) so handler tests run with real
read-your-write semantics and no AWS. assign-projects-through-user-groups
(task 1.5) adds the directory and assignment vocabulary: the shared
``DISPLAY_NAME_SQL`` projection (``btrim``/``NULLIF``/``COALESCE``), the
batched ``display_names``/``group_names``/``group_names_for_users`` reads,
``group_exists``/``group_exists_in``, the one-``UNION ALL`` authority scope,
and the eligible-target count/page queries with ``EXISTS`` subqueries and the
bound ``ILIKE %s ESCAPE '\'`` search (``galaxy_common.directory.escape_like``).
Rows are stored as dicts and projected to positional tuples in the SELECT's
column order (the repository maps rows positionally, as psycopg does).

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
#: returns a dict/list, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset(
    {
        "transitions",
        "place_ref",
        "payload",
        # add-project-reporting-and-appointments (design §2): the TMF646
        # opaque parts and the report snapshot.
        "related_party",
        "related_place",
        "related_entity",
        "snapshot",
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
#: DELETE (add-pm-assignment-and-checklists: the assignment-rule delete). One
#: ``col = %s`` condition (the rule delete by id); the WHERE is applied with the
#: same condition parser as UPDATE/SELECT.
_DELETE_RE = re.compile(
    r"DELETE\s+FROM\s+(?P<table>\w+)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: One WHERE condition: ``col op %s`` (op in ``= >= <= > <``, ``= ANY(%s)``),
#: ``col op 'literal'`` or ``col IS [NOT] NULL``. Conditions are joined with
#: AND by the callers; the fake applies them in order.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)\s*(?:(?:(?P<op>>=|<=|<>|=|>|<)\s*"
    r"(?:ANY\s*\(\s*%s\s*\)|%s|'(?P<literal>[^']*)'))"
    r"|IS\s+(?P<not>NOT\s+)?NULL)",
    re.IGNORECASE,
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

# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 1.5): the new SQL vocabulary
# (design › Data model › Repository and domain SQL, Shared helper API)
# --------------------------------------------------------------------------

#: The single shared display-name expression (``galaxy_common.directory.
#: DISPLAY_NAME_SQL``); the fake recognises it by this shape in the
#: ``display_names`` projection and in the eligible-target page query.
_DISPLAY_NAME_EXPR_RE = re.compile(
    r"COALESCE\s*\(\s*NULLIF\s*\(\s*btrim\s*\(\s*u\.display_name\s*\)\s*,\s*''\s*\)\s*,\s*"
    r"NULLIF\s*\(\s*u\.email\s*,\s*''\s*\)\s*,\s*u\.user_id\s*\)",
    re.IGNORECASE,
)
#: ``directory.display_names``: ``SELECT u.user_id, <DISPLAY_NAME_SQL> AS
#: display_name FROM identity_user u WHERE u.user_id = ANY(%s)``.
_SELECT_DISPLAY_NAMES_RE = re.compile(
    r"^SELECT\s+u\.user_id,\s*(?P<label>.+?)\s+AS\s+display_name\s+"
    r"FROM\s+identity_user\s+u\s+WHERE\s+u\.user_id\s*=\s*ANY\s*\(\s*%s\s*\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: ``directory.group_names_for_users``: the membership ⋈ group batched read.
_SELECT_GROUP_NAMES_FOR_USERS_RE = re.compile(
    r"^SELECT\s+m\.user_id,\s*g\.id,\s*g\.name\s+"
    r"FROM\s+identity_user_group_member\s+m\s+"
    r"JOIN\s+identity_user_group\s+g\s+ON\s+g\.id\s*=\s*m\.group_id\s+"
    r"WHERE\s+m\.user_id\s*=\s*ANY\s*\(\s*%s\s*\)\s+"
    r"ORDER\s+BY\s+m\.user_id(?:\s+ASC)?,\s*g\.name_normalized(?:\s+ASC)?,\s*"
    r"g\.id(?:\s+ASC)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: ``directory.group_authority_scope``: one ``UNION ALL`` query with a literal
#: kind discriminator (member rows first, then admin rows).
_SELECT_GROUP_AUTHORITY_SCOPE_RE = re.compile(
    r"^SELECT\s+group_id,\s*'member'\s+FROM\s+identity_user_group_member\s+"
    r"WHERE\s+user_id\s*=\s*%s\s+UNION\s+ALL\s+"
    r"SELECT\s+group_id,\s*'admin'\s+FROM\s+identity_user_group_admin\s+"
    r"WHERE\s+user_id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: ``directory.group_exists`` / ``group_exists_in``:
#: ``SELECT 1 FROM identity_user_group WHERE id = %s``.
_SELECT_GROUP_EXISTS_RE = re.compile(
    r"^SELECT\s+1\s+FROM\s+identity_user_group\s+WHERE\s+id\s*=\s*%s\s*$",
    re.IGNORECASE,
)
#: The eligible-target ``kind=person`` count and page queries (``EXISTS``
#: subqueries; alias ``u`` for ``identity_user``; the page projects
#: ``DISPLAY_NAME_SQL`` and orders by the label then the user id).
_ELIGIBLE_PERSON_COUNT_RE = re.compile(
    r"^SELECT\s+count\(\*\)\s+FROM\s+identity_user\s+u\s+WHERE\s+"
    r"(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ELIGIBLE_PERSON_PAGE_RE = re.compile(
    r"^SELECT\s+u\.user_id,\s*(?P<label>.+?)\s+AS\s+display_name\s+"
    r"FROM\s+identity_user\s+u\s+WHERE\s+(?P<where>.+?)\s+"
    r"ORDER\s+BY\s+display_name(?:\s+ASC)?,\s*u\.user_id(?:\s+ASC)?\s+"
    r"LIMIT\s+%s\s+OFFSET\s+%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: The eligible-target ``kind=group`` count and page queries (alias ``g`` for
#: ``identity_user_group``; optional ``g.name ILIKE %s ESCAPE '\'``).
_ELIGIBLE_GROUP_COUNT_RE = re.compile(
    r"^SELECT\s+count\(\*\)\s+FROM\s+identity_user_group\s+g"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ELIGIBLE_GROUP_PAGE_RE = re.compile(
    r"^SELECT\s+g\.id,\s*g\.name\s+FROM\s+identity_user_group\s+g"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s+"
    r"ORDER\s+BY\s+g\.name_normalized(?:\s+ASC)?,\s*g\.id(?:\s+ASC)?\s+"
    r"LIMIT\s+%s\s+OFFSET\s+%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: The one shared LIKE predicate text (ADV-2): the pattern is bound as a
#: parameter and escapes through ``galaxy_common.directory.escape_like``.
_ILIKE_ESCAPE_RE = re.compile(r"ILIKE\s+%s\s+ESCAPE\s+'\\'", re.IGNORECASE)


def _as_datetime(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def _compare(row_value: Any, op: str, param: Any) -> bool:
    if row_value is None or param is None:
        # SQL: a comparison against NULL is unknown, so the WHERE never matches
        # (``owner_group_id = NULL`` is false, not ``IS NULL``).
        return False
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
    # Numeric columns sort numerically (the real-DB behaviour — e.g. the
    # assignment-rule ``priority`` ORDER BY); a lexicographic ``str()`` would
    # put "20" before "5". Booleans are ints; a homogeneous column never mixes
    # types, so the key stays comparable within one ORDER BY.
    if isinstance(value, bool):
        return (0, int(value))
    if isinstance(value, (int, float)):
        return (0, value)
    return (0, str(value))


def _sql_display_name(row: dict[str, Any]) -> str:
    """The Python mirror of ``galaxy_common.directory.DISPLAY_NAME_SQL``:
    ``COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''),
    u.user_id)`` — trimmed non-blank recorded name, else email, else the
    identifier (a missing ``display_name``/``email`` key is a null column)."""
    recorded = row.get("display_name")
    trimmed = str(recorded).strip() if recorded is not None else ""
    if trimmed:
        return trimmed
    email = row.get("email")
    if email is not None and str(email) != "":
        return str(email)
    return str(row.get("user_id"))


def _like_match(value: str, pattern: str) -> bool:
    """SQL ``ILIKE %s ESCAPE '\\'`` semantics: case-insensitive match with
    ``%`` (any sequence) and ``_`` (one character) wildcards; a backslash
    escapes the next metacharacter so a search term's ``%``, ``_`` and ``\\``
    match literally (ADV-2)."""
    pieces: list[str] = []
    escaped = False
    for char in pattern:
        if escaped:
            pieces.append(re.escape(char))
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "%":
            pieces.append(".*")
        elif char == "_":
            pieces.append(".")
        else:
            pieces.append(re.escape(char))
    if escaped:
        pieces.append(re.escape("\\"))
    regex = r"\A" + "".join(pieces) + r"\Z"
    return bool(re.match(regex, value, re.IGNORECASE | re.DOTALL))


def _match_single(
    row: dict[str, Any], condition: str, params: tuple[Any, ...], idx: int
) -> tuple[bool, int]:
    """Evaluate one simple condition (``col op %s`` / ``col op 'literal'`` /
    ``col op ANY(%s)`` / ``col IS [NOT] NULL``) against a row; returns the
    match and the advanced param cursor."""
    match = _WHERE_COND_RE.search(condition)
    assert match, f"FakeDSQL: unsupported WHERE condition {condition!r}"
    col = match.group("col")
    rhs = match.group(0)
    if match.group("op") is None:
        # IS [NOT] NULL — consumes no parameter.
        is_null = match.group("not") is None
        value = row.get(col)
        return (value is None if is_null else value is not None), idx
    op = match.group("op")
    if match.group("literal") is not None:
        # A quoted string literal (``source = 'orderFeed'``) — no parameter.
        return _compare(row.get(col), op, match.group("literal")), idx
    value = params[idx]
    idx += 1
    if re.search(r"ANY", rhs, re.IGNORECASE):
        allowed = {str(item) for item in value}
        return str(row.get(col)) in allowed, idx
    return _compare(row.get(col), op, value), idx


def _strip_outer_parens(expr: str) -> str:
    """Strip balanced outer parentheses (only when the group spans the whole
    expression — ``(a OR b) AND c`` keeps its parens)."""
    expr = expr.strip()
    while expr.startswith("(") and expr.endswith(")"):
        depth = 0
        spans_all = True
        for index, char in enumerate(expr):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(expr) - 1:
                    spans_all = False
                    break
        if not spans_all:
            break
        expr = expr[1:-1].strip()
    return expr


def _split_top_level(expr: str, keyword: str) -> list[str]:
    """Split on a top-level SQL keyword (``AND``/``OR``) — never inside
    parentheses (the nested ``((a AND b) OR c OR d)`` predicates of the
    conditional ownership updates)."""
    parts: list[str] = []
    depth = 0
    start = 0
    upper = expr.upper()
    keyword = keyword.upper()
    index = 0
    while index < len(expr):
        char = expr[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and upper.startswith(keyword, index):
            before = expr[index - 1] if index > 0 else " "
            after = (
                expr[index + len(keyword)] if index + len(keyword) < len(expr) else " "
            )
            if before.isspace() and after.isspace():
                parts.append(expr[start:index].strip())
                start = index + len(keyword)
                index += len(keyword)
                continue
        index += 1
    parts.append(expr[start:].strip())
    return [part for part in parts if part]


def _match_condition(
    row: dict[str, Any], condition: str, params: tuple[Any, ...], idx: int
) -> tuple[bool, int]:
    """Evaluate one AND/OR condition, recursing through parenthesized groups
    (``((owner_user_id IS NULL AND owner_group_id IS NULL) OR owner_user_id =
    %s OR owner_group_id = %s)``). Every side is evaluated (deterministic param
    consumption — no short-circuit)."""
    condition = _strip_outer_parens(condition)
    or_sides = _split_top_level(condition, "OR")
    if len(or_sides) > 1:
        matches = False
        for side in or_sides:
            side_match, idx = _match_condition(row, side, params, idx)
            matches = matches or side_match
        return matches, idx
    and_sides = _split_top_level(condition, "AND")
    if len(and_sides) > 1:
        matches = True
        for side in and_sides:
            side_match, idx = _match_condition(row, side, params, idx)
            matches = matches and side_match
        return matches, idx
    return _match_single(row, condition, params, idx)


def _apply_where(
    rows: list[dict[str, Any]], where: str, params: tuple[Any, ...]
) -> tuple[list[dict[str, Any]], int]:
    """Apply an AND-joined WHERE clause; returns the rows and the param cursor."""
    idx = 0
    for condition in _split_top_level(where, "AND"):
        # Param consumption is static per condition, so the cursor advances the
        # same for every row.
        start = idx
        idx += condition.count("%s")
        rows = [
            row for row in rows if _match_condition(row, condition, params, start)[0]
        ]
    return rows, idx


def _split_cols(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_literal(expr: str) -> Any:
    expr = expr.strip()
    if expr.startswith("'") and expr.endswith("'") and len(expr) >= 2:
        return expr[1:-1]
    if expr.lower() == "null":
        # ``SET owner_group_id = NULL`` clears the column (task 1.5).
        return None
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
        self._unique_violation_on: str | None = None  # SQL fragment → UniqueViolation
        # The lost-race hook: (SQL fragment, winner table, winner rows).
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
        """Arm the lost-race simulation: the **first** statement matching
        ``sql_fragment`` raises ``UniqueViolation`` (the transaction aborts),
        and ``winner_rows`` are held pending — applied when the aborted
        transaction rolls back, simulating the concurrent committer whose row
        the retried batch's SELECT must find (design §2)."""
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

        # -- assign-projects-through-user-groups vocabulary (task 1.5) ------
        if _SELECT_GROUP_EXISTS_RE.match(body):
            return self._group_exists(params)
        if _SELECT_GROUP_AUTHORITY_SCOPE_RE.match(body):
            return self._group_authority_scope(params)
        display_match = _SELECT_DISPLAY_NAMES_RE.match(body)
        if display_match:
            assert _DISPLAY_NAME_EXPR_RE.search(display_match.group("label")), (
                "FakeDSQL: display_names must project the shared DISPLAY_NAME_SQL"
            )
            return self._display_names(params)
        if _SELECT_GROUP_NAMES_FOR_USERS_RE.match(body):
            return self._group_names_for_users(params)
        eligible_person_count = _ELIGIBLE_PERSON_COUNT_RE.match(body)
        if eligible_person_count:
            matched_people = self._eligible_person_rows(
                eligible_person_count.group("where"), params, page=False
            )
            return _Result([(len(matched_people),)])
        eligible_person_page = _ELIGIBLE_PERSON_PAGE_RE.match(body)
        if eligible_person_page:
            assert _DISPLAY_NAME_EXPR_RE.search(eligible_person_page.group("label")), (
                "FakeDSQL: the eligible-target page must project DISPLAY_NAME_SQL"
            )
            matched_people = self._eligible_person_rows(
                eligible_person_page.group("where"), params, page=True
            )
            return _Result(
                [(row.get("user_id"), label) for row, label in matched_people]
            )
        eligible_group_count = _ELIGIBLE_GROUP_COUNT_RE.match(body)
        if eligible_group_count:
            matched_groups = self._eligible_group_rows(
                eligible_group_count.group("where"), params, page=False
            )
            return _Result([(len(matched_groups),)])
        eligible_group_page = _ELIGIBLE_GROUP_PAGE_RE.match(body)
        if eligible_group_page:
            matched_groups = self._eligible_group_rows(
                eligible_group_page.group("where"), params, page=True
            )
            return _Result([(row.get("id"), row.get("name")) for row in matched_groups])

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
        r_hs = (match.group("lhs"), match.group("rhs"))
        if ("any" in r_hs[0].lower()) != ("any" in r_hs[1].lower()):
            raise AssertionError(
                "FakeDSQL: effective-coverage query mixes %s and ANY(%s)"
            )
        if "any" in r_hs[0].lower():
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

    # -- assign-projects-through-user-groups reads (task 1.5) -------------

    def _group_exists(self, params: tuple[Any, ...]) -> _Result:
        """``directory.group_exists`` / ``group_exists_in``: whether
        ``identity_user_group`` carries the id."""
        wanted = str(params[0])
        present = any(
            str(row.get("id")) == wanted
            for row in self.tables.get("identity_user_group", [])
        )
        return _Result([(1,)] if present else [])

    def _group_authority_scope(self, params: tuple[Any, ...]) -> _Result:
        """``directory.group_authority_scope``: the ``UNION ALL`` rows with a
        literal kind discriminator — members first, then admins, query order."""
        member_user, admin_user = str(params[0]), str(params[1])
        rows: list[tuple[Any, ...]] = [
            (row.get("group_id"), "member")
            for row in self.tables.get("identity_user_group_member", [])
            if str(row.get("user_id")) == member_user
        ]
        rows.extend(
            (row.get("group_id"), "admin")
            for row in self.tables.get("identity_user_group_admin", [])
            if str(row.get("user_id")) == admin_user
        )
        return _Result(rows)

    def _display_names(self, params: tuple[Any, ...]) -> _Result:
        """``directory.display_names``: the batched display-name projection
        (``DISPLAY_NAME_SQL`` precedence) over the requested user ids."""
        allowed = {str(item) for item in params[0]}
        rows = [
            (row.get("user_id"), _sql_display_name(row))
            for row in self.tables.get("identity_user", [])
            if str(row.get("user_id")) in allowed
        ]
        return _Result(rows)

    def _group_names_for_users(self, params: tuple[Any, ...]) -> _Result:
        """``directory.group_names_for_users``: the ``(user_id, group_id,
        group_name)`` pairs of the membership ⋈ group join, ordered by user,
        group name and id."""
        allowed = {str(item) for item in params[0]}
        groups = {
            str(row.get("id")): row
            for row in self.tables.get("identity_user_group", [])
        }
        records: list[dict[str, Any]] = []
        for membership in self.tables.get("identity_user_group_member", []):
            user_id = str(membership.get("user_id"))
            if user_id not in allowed:
                continue
            group = groups.get(str(membership.get("group_id")))
            if group is None:
                continue
            records.append(
                {
                    "user_id": user_id,
                    "group_id": group.get("id"),
                    "group_name": group.get("name"),
                    "sorted_name": str(
                        group.get("name_normalized")
                        or str(group.get("name") or "").strip().casefold()
                    ),
                }
            )
        records.sort(
            key=lambda record: (
                record["user_id"],
                record["sorted_name"],
                str(record["group_id"]),
            )
        )
        return _Result(
            [
                (record["user_id"], record["group_id"], record["group_name"])
                for record in records
            ]
        )

    def _has_project_manager_role(self, user_id: str) -> bool:
        role_ids = {
            str(row.get("id"))
            for row in self.tables.get("identity_role", [])
            if str(row.get("name")) == "customerProjectManager"
        }
        return any(
            str(row.get("user_id")) == user_id and str(row.get("role_id")) in role_ids
            for row in self.tables.get("identity_user_role", [])
        )

    def _covers_directly(self, user_id: str, customer: str) -> bool:
        return any(
            str(row.get("user_id")) == user_id
            and str(row.get("customer_key")) == customer
            for row in self.tables.get("identity_customer_assignment", [])
        )

    def _covers_via_group(self, user_id: str, customer: str) -> bool:
        group_ids = {
            str(row.get("group_id"))
            for row in self.tables.get("identity_user_group_member", [])
            if str(row.get("user_id")) == user_id
        }
        return any(
            str(row.get("group_id")) in group_ids
            and str(row.get("customer_key")) == customer
            for row in self.tables.get("identity_user_group_customer", [])
        )

    def _is_group_member(self, user_id: str, group_id: str) -> bool:
        return any(
            str(row.get("user_id")) == user_id and str(row.get("group_id")) == group_id
            for row in self.tables.get("identity_user_group_member", [])
        )

    def _any_group_name_matches(self, user_id: str, pattern: str) -> bool:
        groups = {
            str(row.get("id")): row
            for row in self.tables.get("identity_user_group", [])
        }
        for membership in self.tables.get("identity_user_group_member", []):
            if str(membership.get("user_id")) != user_id:
                continue
            group = groups.get(str(membership.get("group_id")))
            if group is not None and _like_match(str(group.get("name") or ""), pattern):
                return True
        return False

    def _eligible_person_rows(
        self, where: str, params: tuple[Any, ...], *, page: bool
    ) -> list[tuple[dict[str, Any], str]]:
        """The eligible-target ``kind=person`` rows (project or task WHERE,
        optional group-membership and search predicates, page limit/offset).

        Project: active user holding the project-manager role, effectively
        covering the project customer (direct ∪ group); a group-owned project
        read by the owning group's administrator adds the membership
        predicate. Task: any active user other than the task's current owner.
        The search predicate matches the display-name expression or a group
        name with the bound ``ILIKE %s ESCAPE '\\'`` pattern (both bound, the
        same escaped pattern twice)."""
        normalized = re.sub(r"\s+", " ", where).strip()
        idx = 0
        is_task = "<> COALESCE(%s, '')" in normalized
        current_owner: Any = None
        customer: Any = None
        customer_group: Any = None
        if is_task:
            current_owner = params[idx]
            idx += 1
        else:
            if (
                "customerProjectManager" not in normalized
                or "identity_customer_assignment ca" not in normalized
            ):
                raise AssertionError(
                    f"FakeDSQL: unrecognised eligible-person WHERE: {where!r}"
                )
            customer = params[idx]
            idx += 1
            customer_group = params[idx]
            idx += 1
        has_group_predicate = "gm.group_id = %s" in normalized
        group_filter: Any = None
        if has_group_predicate:
            group_filter = params[idx]
            idx += 1
        has_search = _ILIKE_ESCAPE_RE.search(normalized) is not None
        name_pattern: Any = None
        group_pattern: Any = None
        if has_search:
            name_pattern = params[idx]
            idx += 1
            group_pattern = params[idx]
            idx += 1
        limit = offset = 0
        if page:
            if len(params) != idx + 2:
                raise AssertionError(
                    "FakeDSQL: eligible-person page expects the limit/offset binds"
                )
            limit = int(params[idx])
            offset = int(params[idx + 1])
        elif len(params) != idx:
            raise AssertionError(
                "FakeDSQL: eligible-person count received unexpected extra binds"
            )
        matched: list[tuple[dict[str, Any], str]] = []
        for row in self.tables.get("identity_user", []):
            user_id = str(row.get("user_id"))
            if str(row.get("status")) != "active":
                continue
            if is_task:
                excluded = "" if current_owner is None else str(current_owner)
                if user_id == excluded:
                    continue
            else:
                if not self._has_project_manager_role(user_id):
                    continue
                if not (
                    self._covers_directly(user_id, str(customer))
                    or self._covers_via_group(user_id, str(customer_group))
                ):
                    continue
            if group_filter is not None and not self._is_group_member(
                user_id, str(group_filter)
            ):
                continue
            label = _sql_display_name(row)
            if has_search and not (
                _like_match(label, str(name_pattern))
                or self._any_group_name_matches(user_id, str(group_pattern))
            ):
                continue
            matched.append((dict(row), label))
        matched.sort(key=lambda pair: (pair[1], str(pair[0].get("user_id"))))
        if page:
            matched = matched[offset : offset + limit]
        return matched

    def _eligible_group_rows(
        self, where: str | None, params: tuple[Any, ...], *, page: bool
    ) -> list[dict[str, Any]]:
        """The eligible-target ``kind=group`` rows: every user group, with the
        optional ``g.name ILIKE %s ESCAPE '\\'`` search, ordered by
        ``name_normalized`` then id."""
        rows = [dict(row) for row in self.tables.get("identity_user_group", [])]
        idx = 0
        if where:
            normalized = re.sub(r"\s+", " ", where).strip()
            if "g.name" not in normalized or not _ILIKE_ESCAPE_RE.search(normalized):
                raise AssertionError(
                    f"FakeDSQL: unrecognised eligible-group WHERE: {where!r}"
                )
            pattern = str(params[idx])
            idx += 1
            rows = [
                row for row in rows if _like_match(str(row.get("name") or ""), pattern)
            ]
        limit = offset = 0
        if page:
            if len(params) != idx + 2:
                raise AssertionError(
                    "FakeDSQL: eligible-group page expects the limit/offset binds"
                )
            limit = int(params[idx])
            offset = int(params[idx + 1])
        elif len(params) != idx:
            raise AssertionError(
                "FakeDSQL: eligible-group count received unexpected extra binds"
            )
        rows.sort(
            key=lambda row: (
                str(
                    row.get("name_normalized")
                    or str(row.get("name") or "").strip().casefold()
                ),
                str(row.get("id")),
            )
        )
        if page:
            rows = rows[offset : offset + limit]
        return rows

    def _insert(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        cols = _split_cols(match.group("cols"))
        value_exprs = [v.strip() for v in match.group("ph").split(",")]
        row: dict[str, Any] = {}
        param_idx = 0
        for col, expr in zip(cols, value_exprs, strict=True):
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
            # Multi-key ORDER BY: stable sort applied from the least
            # significant key to the most significant.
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

        updated = 0
        for row in rows:
            row_snapshot = tuple(sorted((k, str(v)) for k, v in row.items()))
            if row_snapshot in live_keys:
                for col, value in assignments:
                    row[col] = value
                updated += 1
        return _Result([], rowcount=updated)

    def _delete(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        """Remove the rows the WHERE matches (the rule delete by id)."""
        table = match.group("table")
        where_clause = match.group("where")
        rows = self.tables.get(table, [])
        live, _ = _apply_where([dict(r) for r in rows], where_clause, params)
        live_keys = {tuple(sorted((k, str(v)) for k, v in row.items())) for row in live}
        remaining = [
            row
            for row in rows
            if tuple(sorted((k, str(v)) for k, v in row.items())) not in live_keys
        ]
        deleted = len(rows) - len(remaining)
        self.tables[table] = remaining
        return _Result([], rowcount=deleted)

    # -- test helpers -----------------------------------------------------
    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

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

    def seed_identity_user(
        self,
        user_id: str,
        *,
        email: str | None = None,
        display_name: str | None = None,
        status: str = "active",
    ) -> None:
        """Seed an ``identity_user`` directory-mirror row (assign-projects-
        through-user-groups task 1.5). ``display_name`` defaults to ``None``
        (the column has no writer in this change; the resolution falls back to
        the email, then the user identifier)."""
        self.seed(
            "identity_user",
            [
                {
                    "user_id": user_id,
                    "email": email,
                    "display_name": display_name,
                    "status": status,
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
            # The lost-race simulation: the concurrent committer's row was
            # committed while our transaction aborted — it survives the
            # rollback and the retry's SELECT finds it.
            self._conn._apply_pending_race()


class FakeDSQLProvider:
    """ConnectionProvider returning one fixed :class:`FakeDSQL` connection."""

    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass
