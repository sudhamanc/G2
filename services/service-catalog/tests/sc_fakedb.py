"""In-memory DSQL fake for the service-catalog promotion/sweep handler tests
(test-only).

Adapted from the product-catalog ``FakeDSQL``: it understands the fixed SQL
vocabulary the service-catalog repository + promotions + sweep issue (INSERT /
SELECT with WHERE / ORDER BY / LIMIT / OFFSET / COUNT / the ``MAX(version_number)``
aggregate / UPDATE / DELETE over the ``service_catalog_*`` tables) so handler
tests run with real read-your-write semantics, transactional rollback (the
promotion apply's atomicity) and no AWS. Rows are stored as dicts and projected
to positional tuples in the SELECT's column order (the repository maps rows
positionally, as psycopg does).

Special cases (test helpers, mirroring the product-catalog fake):

- the ``service_catalog_promotion_family_guard`` upsert (write-skew serializer);
- the ``service_catalog_rule_head`` upsert (delivered G1 technique);
- the sweep reference-guard JOIN (``service_catalog_rule r JOIN
  service_catalog_rule_target t``);
- the ``MAX(version_number)`` aggregate for both ``service_catalog_spec`` and
  ``service_catalog_rule``.

This is a test helper, not shipped surface. Comparison normalises values with
``str()`` so a ``uuid.UUID`` path id matches a stored uuid and a text sub
matches a text column.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeDSQLProvider"]

#: The jsonb columns of this schema. psycopg deserializes jsonb to Python
#: objects on read, so the fake parses the JSON string on write — a SELECT then
#: returns a dict/list, exactly as the real DSQL connector does.
_JSONB_COLUMNS = frozenset(
    {
        "allowed_values",  # service_catalog_characteristic / service_catalog_modifier
        "condition",  # service_catalog_rule / service_catalog_archetype_variant
        "mappings",  # service_catalog_rule_target
        "old_values",  # service_catalog_audit_record
        "new_values",
        "context",
        "payload",  # service_catalog_outbox
        "applicable_modifiers",  # service_catalog_archetype
    }
)

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)"
    r"(?P<tail>.*)",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>(?:(?!\s+ORDER\s+BY\s|\s+LIMIT\s).)+?))?"
    r"(?:\s+ORDER\s+BY\s+(?P<order>.+?))?"
    r"(?:\s+LIMIT\s+(?P<limit>%s|\d+)(?:\s+OFFSET\s+(?P<offset>%s|\d+))?)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MAX_VERSION_RE = re.compile(
    r"SELECT\s+COALESCE\(MAX\(version_number\),\s*0\)\s+FROM\s+"
    r"(?P<table>service_catalog_spec|service_catalog_rule)"
    r"\s+WHERE\s+(?P<wcol>family_key|product_spec_id)\s*=\s*%s"
    r"\s+AND\s+environment\s*=\s*%s\s*$",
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
#: gate's ``valid_from > now()``) or ``col IS [NOT] NULL``.
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)\s*(?:(?:(?P<op>>=|<=|<>|=|>|<)\s*(?:ANY\s*\(\s*%s\s*\)|%s|(?P<now>now\s*\(\s*\))|'(?P<lit>[^']*)'))"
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
    # (``id > %s``) and text ordering.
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


def _sort_key_col(column: str) -> Callable[[dict[str, Any]], tuple[int, object]]:
    def key(row: dict[str, Any]) -> tuple[int, object]:
        return _sort_key(row.get(column))

    return key


def _join_sort_key(
    archetype: dict[str, Any], variant: dict[str, Any]
) -> tuple[tuple[int, object], str, int]:
    return (
        _sort_key(archetype.get("created_at")),
        str(archetype.get("id")),
        int(variant.get("position", 0)),
    )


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


def _is_param(expr: str) -> bool:
    """True for a ``%s`` placeholder (with an optional ``::type`` cast)."""
    return expr.strip().split("::")[0].strip() == "%s"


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

        identity = self._identity_read(body, params)
        if identity is not None:
            return identity

        # -- special cases (test helpers) ---------------------------------
        registry_guard = self._registry_guard_upsert(body, params)
        if registry_guard is not None:
            return registry_guard
        registry_join = self._registry_variant_join(body, params)
        if registry_join is not None:
            return registry_join
        guard = self._family_guard_upsert(body, params)
        if guard is not None:
            return guard
        head = self._rule_head_upsert(body, params)
        if head is not None:
            return head
        reference = self._reference_guard(body, params)
        if reference is not None:
            return reference
        referrer = self._rule_referrer(body, params)
        if referrer is not None:
            return referrer

        max_version = _MAX_VERSION_RE.match(body)
        if max_version:
            return self._max_version(max_version, params)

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

    # -- special cases ----------------------------------------------------
    def _registry_guard_upsert(
        self, body: str, params: tuple[Any, ...]
    ) -> _Result | None:
        """The ``service_catalog_registry_guard`` upsert (write-skew
        serializer, F-1): increment the existing row's ``row_version`` or
        insert ``(guard_key, 1)``."""
        if "service_catalog_registry_guard" not in body:
            return None
        if "ON CONFLICT" not in body.upper():
            return None
        if (
            not body.lstrip()
            .upper()
            .startswith("INSERT INTO SERVICE_CATALOG_REGISTRY_GUARD")
        ):
            return None
        key = str(params[0])
        rows = self.tables.setdefault("service_catalog_registry_guard", [])
        for existing in rows:
            if str(existing.get("guard_key")) == key:
                existing["row_version"] = int(existing.get("row_version", 0)) + 1
                existing["updated_at"] = datetime.now(UTC)
                return _Result([], rowcount=1)
        rows.append(
            {
                "guard_key": key,
                "row_version": 1,
                "updated_at": datetime.now(UTC),
            }
        )
        return _Result([], rowcount=1)

    def _registry_variant_join(
        self, body: str, params: tuple[Any, ...]
    ) -> _Result | None:
        """The three registry guard queries joining archetype variants to their
        archetype: the pattern referred by a variant, active archetypes' variant
        pattern references, and active archetypes' variant conditions."""
        if "JOIN service_catalog_archetype a ON a.id = v.archetype_id" not in body:
            return None
        archetypes = self.tables.get("service_catalog_archetype", [])
        variants = self.tables.get("service_catalog_archetype_variant", [])
        by_id = {str(a.get("id")): a for a in archetypes}
        linked = [
            (v, by_id[str(v.get("archetype_id"))])
            for v in variants
            if str(v.get("archetype_id")) in by_id
        ]
        if body.startswith(
            "SELECT a.id, a.code, a.status FROM service_catalog_archetype_variant v"
        ):
            pattern_id = str(params[0])
            matches = [
                (v, a) for v, a in linked if str(v.get("pattern_id")) == pattern_id
            ]
            matches.sort(key=lambda pair: _join_sort_key(pair[1], pair[0]))
            if not matches:
                return _Result([])
            _, a = matches[0]
            return _Result([(a["id"], a["code"], a["status"])])
        active = [(v, a) for v, a in linked if str(a.get("status")) == "active"]
        active.sort(key=lambda pair: _join_sort_key(pair[1], pair[0]))
        if body.startswith(
            "SELECT a.id, a.code, v.pattern_id FROM service_catalog_archetype_variant v"
        ):
            return _Result([(a["id"], a["code"], v["pattern_id"]) for v, a in active])
        if body.startswith(
            "SELECT a.id, a.code, v.condition FROM service_catalog_archetype_variant v"
        ):
            return _Result(
                [(a["id"], a["code"], v.get("condition")) for v, a in active]
            )
        return None

    def _family_guard_upsert(
        self, body: str, params: tuple[Any, ...]
    ) -> _Result | None:
        """The ``service_catalog_promotion_family_guard`` upsert (write-skew
        serializer): increment the existing row's ``row_version`` or insert."""
        if "service_catalog_promotion_family_guard" not in body:
            return None
        if "ON CONFLICT" not in body.upper():
            return None
        family_key = str(params[0])
        guard_rows = self.tables.setdefault(
            "service_catalog_promotion_family_guard", []
        )
        for existing in guard_rows:
            if str(existing.get("family_key")) == family_key:
                existing["row_version"] = int(existing.get("row_version", 0)) + 1
                return _Result([])
        guard_rows.append({"family_key": family_key, "row_version": 1})
        return _Result([])

    def _rule_head_upsert(self, body: str, params: tuple[Any, ...]) -> _Result | None:
        """The ``service_catalog_rule_head`` upsert (delivered G1 technique):
        point ``(product_spec_id, environment)`` at the applied rule."""
        if "service_catalog_rule_head" not in body:
            return None
        if "ON CONFLICT" not in body.upper():
            return None
        product_spec_id = str(params[0])
        environment = str(params[1])
        insert_rule_id = str(params[2])
        update_rule_id = str(params[3]) if len(params) > 3 else insert_rule_id
        head_rows = self.tables.setdefault("service_catalog_rule_head", [])
        for existing in head_rows:
            if (
                str(existing.get("product_spec_id")) == product_spec_id
                and str(existing.get("environment")) == environment
            ):
                existing["active_rule_id"] = update_rule_id
                existing["row_version"] = int(existing.get("row_version", 0)) + 1
                existing["updated_at"] = datetime.now(UTC)
                return _Result([])
        head_rows.append(
            {
                "product_spec_id": product_spec_id,
                "environment": environment,
                "active_rule_id": insert_rule_id,
                "row_version": 1,
                "updated_at": datetime.now(UTC),
            }
        )
        return _Result([])

    def _reference_guard(self, body: str, params: tuple[Any, ...]) -> _Result | None:
        """The sweep reference-guard JOIN: a candidate is guarded when an active
        rule in the same environment targets it."""
        if "JOIN service_catalog_rule_target" not in body:
            return None
        spec_id = str(params[0])
        environment = str(params[1])
        rules = self.tables.get("service_catalog_rule", [])
        targets = self.tables.get("service_catalog_rule_target", [])
        active_rule_ids = {
            str(r["id"])
            for r in rules
            if str(r.get("lifecycle_status")) == "active"
            and str(r.get("environment") or "dev") == environment
        }
        for t in targets:
            if (
                str(t.get("spec_id")) == spec_id
                and str(t.get("rule_id")) in active_rule_ids
            ):
                return _Result([(1,)])
        return _Result([])

    def _rule_referrer(self, body: str, params: tuple[Any, ...]) -> _Result | None:
        """The ``rule_referrer_of_spec`` JOIN (the spec-delete guard): the first
        rule — in the requested lifecycle states — with a target on this spec
        version, ordered by ``(created_at, id)``. Returns the four projected
        columns (id, lifecycle_status, product_spec_id, version_number)."""
        if "JOIN service_catalog_rule r ON r.id = t.rule_id" not in body:
            return None
        spec_id = str(params[0])
        states = {str(s) for s in params[1]}
        rules = self.tables.get("service_catalog_rule", [])
        targets = self.tables.get("service_catalog_rule_target", [])
        rule_by_id = {str(r["id"]): r for r in rules}
        referrer_ids = {
            str(t.get("rule_id")) for t in targets if str(t.get("spec_id")) == spec_id
        }
        candidates = [
            rule_by_id[rid]
            for rid in referrer_ids
            if rid in rule_by_id
            and str(rule_by_id[rid].get("lifecycle_status")) in states
        ]
        candidates.sort(key=lambda r: (str(r.get("created_at")), str(r.get("id"))))
        if not candidates:
            return _Result([])
        r = candidates[0]
        return _Result(
            [
                (
                    r["id"],
                    r["lifecycle_status"],
                    r["product_spec_id"],
                    r["version_number"],
                )
            ]
        )

    def _max_version(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        wcol = match.group("wcol")
        key = str(params[0])
        environment = str(params[1])
        rows = self.tables.get(table, [])
        max_v = max(
            (
                int(row["version_number"])
                for row in rows
                if str(row.get(wcol)) == key
                and str(row.get("environment") or "dev") == environment
            ),
            default=0,
        )
        return _Result([(max_v,)])

    # -- operations -------------------------------------------------------
    def _insert(self, match: re.Match[str], params: tuple[Any, ...]) -> _Result:
        table = match.group("table")
        cols = _split_cols(match.group("cols"))
        value_exprs = [v.strip() for v in match.group("ph").split(",")]
        row: dict[str, Any] = {}
        param_idx = 0
        for col, expr in zip(cols, value_exprs):
            if _is_param(expr):
                value = params[param_idx]
                if col in _JSONB_COLUMNS and isinstance(value, str):
                    value = json.loads(value)
                row[col] = value
                param_idx += 1
            else:
                row[col] = _parse_literal(expr)
        # Apply the DDL column defaults the real DSQL supplies (the repository's
        # copy/insert statements omit them): ``row_version`` 0, the timestamp
        # columns ``now()``. Seeded rows bypass this (they carry their own).
        now = datetime.now(UTC)
        if "row_version" not in row:
            row["row_version"] = 0
        if "created_at" not in row:
            row["created_at"] = now
        if "updated_at" not in row:
            row["updated_at"] = now
        if "recorded_at" not in row:
            row["recorded_at"] = now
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
            terms = [term.strip() for term in order.split(",")]
            for term in reversed(terms):
                parts = term.split()
                column = parts[0]
                reverse = len(parts) > 1 and parts[1].upper() == "DESC"
                rows.sort(key=_sort_key_col(column), reverse=reverse)

        cols_raw = match.group("cols").strip()
        cols = _split_cols(cols_raw)
        projected = [tuple(row.get(col) for col in cols) for row in rows]

        limit_raw = match.group("limit")
        if limit_raw is not None:
            if limit_raw == "%s":
                limit = int(params[idx])
                idx += 1
            else:
                limit = int(limit_raw)
            offset = 0
            offset_raw = match.group("offset")
            if offset_raw is not None:
                if offset_raw == "%s":
                    offset = int(params[idx])
                    idx += 1
                else:
                    offset = int(offset_raw)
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
        increments: list[tuple[str, int]] = []
        set_param_count = 0
        for part in set_clause.split(","):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"(\w+)\s*=\s*(.+)", part)
            if not m:
                continue
            col, expr = m.group(1), m.group(2).strip()
            # ``col = col + N`` — an increment of the current row value.
            inc = re.match(rf"{col}\s*\+\s*(\d+)$", expr)
            if inc:
                increments.append((col, int(inc.group(1))))
                continue
            if _is_param(expr):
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
                for col, amount in increments:
                    row[col] = int(row.get(col, 0)) + amount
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


def test_fakedb_group_coverage_resolves_through_shared_directory() -> None:
    """Self-test (add-user-groups, task 2.5): the catalog fake answers the
    shared effective-coverage resolution (direct assignments ∪ group-covered
    customers) as ``galaxy_common.directory`` issues it."""
    from galaxy_common import directory

    conn = FakeDSQL()
    conn.seed_customer_assignment("pm-1", "customer-a")
    conn.seed_group("g-1", name="Connectivity PMs")
    conn.seed_group_membership("g-1", "pm-1")
    conn.seed_group_customers("g-1", ["customer-b"])
    provider = FakeDSQLProvider(conn)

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
