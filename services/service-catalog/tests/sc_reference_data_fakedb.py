"""In-memory DSQL fake for the service-catalog reference-data tests (test-only).

Understands exactly the SQL vocabulary :mod:`service_catalog.reference_data`
issues (SELECT by id / by (type, code) / COUNT / page, INSERT, the guarded
retirement UPDATE, the content UPDATE, the outbox INSERT and the conditional
publish marking) so the handler tests run with real read-your-write semantics
and no AWS. Rows are stored as dicts and projected to positional tuples in the
SELECT's column order (the module maps rows positionally, as psycopg does).

This is a test helper, not shipped surface.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import psycopg

__all__ = ["ReferenceDSQL", "ReferenceProvider"]

_ENTRY_COLUMNS = (
    "id, type, code, name, description, status, attributes, "
    "created_by, created_at, updated_at"
)

_SELECT_BY_ID_RE = re.compile(
    r"SELECT\s+.+\s+FROM\s+service_catalog_reference_data\s+WHERE\s+id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_BY_TYPE_CODE_RE = re.compile(
    r"SELECT\s+.+\s+FROM\s+service_catalog_reference_data\s+"
    r"WHERE\s+type\s*=\s*%s\s+AND\s+code\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+service_catalog_reference_data"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_PAGE_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+service_catalog_reference_data"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"\s+ORDER\s+BY\s+(?P<order>\w+(?:\s+(?:ASC|DESC))?"
    r"(?:\s*,\s*\w+(?:\s+(?:ASC|DESC))?)*)"
    r"\s+LIMIT\s+%s\s+OFFSET\s+%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_ENTRY_RE = re.compile(
    r"INSERT\s+INTO\s+service_catalog_reference_data\s*\((?P<cols>[^)]*)\)\s*"
    r"VALUES\s*\((?P<ph>[^)]*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_RETIRE_RE = re.compile(
    r"UPDATE\s+service_catalog_reference_data\s+"
    r"SET\s+status\s*=\s*'retired',\s*updated_at\s*=\s*now\(\)\s+"
    r"WHERE\s+id\s*=\s*%s\s+AND\s+status\s*=\s*'active'\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_CONTENT_RE = re.compile(
    r"UPDATE\s+service_catalog_reference_data\s+"
    r"SET\s+name\s*=\s*%s,\s*description\s*=\s*%s,\s*attributes\s*=\s*%s,\s*"
    r"updated_at\s*=\s*now\(\)\s+WHERE\s+id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_OUTBOX_RE = re.compile(
    r"INSERT\s+INTO\s+service_catalog_outbox\s*\([^)]*\)\s*VALUES\s*\([^)]*\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MARK_PUBLISHED_RE = re.compile(
    r"UPDATE\s+service_catalog_outbox\s+SET\s+published_at\s*=\s*now\(\)\s+"
    r"WHERE\s+id\s*=\s*%s\s+AND\s+published_at\s+IS\s+NULL\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _sort_key(value: Any) -> tuple[int, object]:
    """Timestamps (ISO strings) sort as datetimes; everything else as text."""
    if isinstance(value, str):
        try:
            return (1, datetime.fromisoformat(value).timestamp())
        except ValueError:
            return (0, value)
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


class _Result:
    """psycopg-cursor stand-in: ``fetchall()`` and ``rowcount`` are used."""

    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class ReferenceDSQL:
    """Stateful in-memory DSQL connection for the reference-data vocabulary."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self.outbox: list[dict[str, Any]] = []
        self.audit: list[tuple[Any, ...]] = []
        # add-user-groups (task 2.5): the four identity user-group tables and
        # the direct assignments, answered for the shared effective-coverage
        # resolution the policy helper issues.
        self.identity: dict[str, list[dict[str, Any]]] = {
            "identity_user_group": [],
            "identity_user_group_admin": [],
            "identity_user_group_member": [],
            "identity_user_group_customer": [],
            "identity_customer_assignment": [],
        }
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []

    # -- transaction context manager -------------------------------------
    def transaction(self) -> _Txn:
        return _Txn()

    # -- execute ----------------------------------------------------------
    def execute(self, sql: str, params: Any = None) -> _Result:
        self.executed.append((sql, tuple(params) if params is not None else None))
        body = sql.strip().rstrip(";")
        params = tuple(params) if params is not None else ()

        if _SELECT_BY_ID_RE.match(body):
            entry_id = params[0]
            rows = [e for e in self.entries if str(e["id"]) == str(entry_id)]
            return _Result([self._project(e) for e in rows])

        if _SELECT_BY_TYPE_CODE_RE.match(body):
            type_, code = params[0], params[1]
            rows = [
                e
                for e in self.entries
                if str(e["type"]) == str(type_) and str(e["code"]) == str(code)
            ]
            return _Result([self._project(e) for e in rows])

        count = _COUNT_RE.match(body)
        if count:
            rows = self.entries
            where = count.group("where")
            if where:
                rows, _ = self._apply_filters(rows, where, params)
            return _Result([(len(rows),)])

        page = _SELECT_PAGE_RE.match(body)
        if page:
            rows = self.entries
            where = page.group("where")
            idx = 0
            if where:
                rows, idx = self._apply_filters(rows, where, params)
            # Stable multi-pass sort, least-significant key first, so a
            # two-column ``ORDER BY created_at, id`` is applied in order.
            ordered = list(rows)
            for col, reverse in reversed(_parse_order_spec(page.group("order"))):
                ordered.sort(
                    key=lambda row, c=col: _sort_key(row.get(c)),
                    reverse=reverse,
                )
            limit, offset = params[idx], params[idx + 1]
            cols = [c.strip() for c in page.group("cols").split(",")]
            projected = [tuple(row.get(c) for c in cols) for row in ordered]
            return _Result(projected[offset : offset + limit])

        insert = _INSERT_ENTRY_RE.match(body)
        if insert:
            cols = [c.strip() for c in insert.group("cols").split(",")]
            row: dict[str, Any] = {}
            for index, col in enumerate(cols):
                value = params[index]
                if col == "attributes" and isinstance(value, str):
                    value = json.loads(value)
                row[col] = value
            # The DDL's UNIQUE (type, code) — SQLSTATE 23505.
            if any(
                str(existing["type"]) == str(row["type"])
                and str(existing["code"]) == str(row["code"])
                for existing in self.entries
            ):
                raise psycopg.errors.UniqueViolation(
                    "duplicate key value violates unique constraint "
                    '"uq_sc_reference_data_type_code"'
                )
            # The DDL defaults the fake does not receive as parameters.
            row.setdefault("created_at", "2026-12-16T00:00:00+00:00")
            row.setdefault("updated_at", "2026-12-16T00:00:00+00:00")
            self.entries.append(row)
            return _Result([])

        if _RETIRE_RE.match(body):
            entry_id = params[0]
            matched = 0
            for entry in self.entries:
                if str(entry["id"]) == str(entry_id) and entry["status"] == "active":
                    entry["status"] = "retired"
                    matched += 1
            return _Result([], rowcount=matched)

        update = _UPDATE_CONTENT_RE.match(body)
        if update:
            name, description, attributes, entry_id = params
            for entry in self.entries:
                if str(entry["id"]) == str(entry_id):
                    entry["name"] = name
                    entry["description"] = description
                    entry["attributes"] = (
                        json.loads(attributes)
                        if isinstance(attributes, str)
                        else attributes
                    )
            return _Result([], rowcount=1)

        if _INSERT_OUTBOX_RE.match(body):
            row_id, aggregate_id, event_type, payload = params
            self.outbox.append(
                {
                    "id": row_id,
                    "aggregate_id": aggregate_id,
                    "event_type": event_type,
                    "payload": json.loads(payload),
                }
            )
            return _Result([])

        if _MARK_PUBLISHED_RE.match(body):
            for row in self.outbox:
                if str(row["id"]) == str(params[0]):
                    row["published_at"] = "marked"
            return _Result([])

        # The policy helper's coverage lookup and deny/503 audit write
        # (py-common ``policy.authorize``) run through the same provider.
        identity = self._identity_read(body, params)
        if identity is not None:
            return identity
        if body.lower().startswith("insert into identity_audit_entry"):
            self.audit.append(tuple(params))
            return _Result([])

        raise AssertionError(f"ReferenceDSQL: unrecognised SQL: {sql!r}")

    # -- identity-directory reads (add-user-groups, task 2.5) -------------
    def _identity_read(self, body: str, params: tuple[Any, ...]) -> _Result | None:
        """Answer the effective-coverage reads ``galaxy_common.directory``
        issues: direct assignments ∪ group-covered customers (``UNION ALL`` +
        ``JOIN``), the ``ANY(%s)`` union for a program manager's supervised
        PMs, ``covers_customer`` and the administered-group ids."""
        if "identity_user_group_admin" in body:
            user_id = str(params[0])
            rows = self.identity["identity_user_group_admin"]
            return _Result(
                [
                    (row.get("group_id"),)
                    for row in rows
                    if str(row.get("user_id")) == user_id
                ]
            )
        if (
            "identity_user_group_member" in body
            and "identity_user_group_customer" in body
        ):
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
        if "identity_customer_assignment" in body:
            # The plain direct-assignment read.
            assignments = self.identity["identity_customer_assignment"]
            if "ANY(%s)" in body:
                user_ids = {str(value) for value in params[0]}
            else:
                user_ids = {str(params[0])}
            return _Result(
                [
                    (row.get("customer_key"),)
                    for row in assignments
                    if str(row.get("user_id")) in user_ids
                ]
            )
        return None

    def _coverage_rows(self, user_ids: set[str]) -> list[tuple[Any, ...]]:
        """Direct ``customer_key`` rows followed by the group-covered rows
        (``identity_user_group_member`` ⋈ ``identity_user_group_customer``),
        in the ``UNION ALL`` order (duplicates kept; ``directory`` dedupes)."""
        rows: list[tuple[Any, ...]] = []
        for assignment in self.identity["identity_customer_assignment"]:
            if str(assignment.get("user_id")) in user_ids:
                rows.append((assignment.get("customer_key"),))
        membership_groups = [
            str(member.get("group_id"))
            for member in self.identity["identity_user_group_member"]
            if str(member.get("user_id")) in user_ids
        ]
        customers = self.identity["identity_user_group_customer"]
        for group_id in membership_groups:
            for customer in customers:
                if str(customer.get("group_id")) == group_id:
                    rows.append((customer.get("customer_key"),))
        return rows

    def _covers_direct(self, user_id: str, customer_key: str) -> bool:
        return any(
            str(row.get("user_id")) == user_id
            and str(row.get("customer_key")) == customer_key
            for row in self.identity["identity_customer_assignment"]
        )

    def _covers_group(self, user_id: str, customer_key: str) -> bool:
        group_ids = {
            str(member.get("group_id"))
            for member in self.identity["identity_user_group_member"]
            if str(member.get("user_id")) == user_id
        }
        return any(
            str(row.get("group_id")) in group_ids
            and str(row.get("customer_key")) == customer_key
            for row in self.identity["identity_user_group_customer"]
        )

    # -- identity seed helpers (add-user-groups, task 2.5) ----------------
    def seed_group(self, group_id: str, *, name: str | None = None) -> None:
        """Seed an ``identity_user_group`` parent row (test setup)."""
        display = name or f"Group {group_id}"
        groups = self.identity["identity_user_group"]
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
        self.identity["identity_user_group_admin"].append(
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
        self.identity["identity_user_group_member"].append(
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
        for customer_key in customer_keys:
            self.identity["identity_user_group_customer"].append(
                {
                    "id": str(uuid.uuid4()),
                    "group_id": group_id,
                    "customer_key": customer_key,
                    "added_at": datetime.now(UTC),
                }
            )

    def seed_customer_assignment(self, user_id: str, customer_key: str) -> None:
        """Seed a direct ``identity_customer_assignment`` row."""
        self.identity["identity_customer_assignment"].append(
            {"user_id": user_id, "customer_key": customer_key}
        )

    # -- helpers -----------------------------------------------------------
    def _project(self, entry: dict[str, Any]) -> tuple[Any, ...]:
        return (
            entry["id"],
            entry["type"],
            entry["code"],
            entry["name"],
            entry["description"],
            entry["status"],
            entry["attributes"],
            entry["created_by"],
            entry["created_at"],
            entry["updated_at"],
        )

    def _apply_filters(
        self, rows: list[dict[str, Any]], where: str, params: tuple[Any, ...]
    ) -> tuple[list[dict[str, Any]], int]:
        """The fixed ``type = %s AND status = %s`` condition pair."""
        idx = 0
        for condition in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
            match = re.match(r"(\w+)\s*=\s*%s\s*$", condition.strip())
            assert match, f"ReferenceDSQL: unsupported WHERE {condition!r}"
            col = match.group(1)
            value = params[idx]
            idx += 1
            rows = [row for row in rows if str(row.get(col)) == str(value)]
        return rows, idx


class _Txn:
    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


class ReferenceProvider:
    """ConnectionProvider returning one fixed :class:`ReferenceDSQL`."""

    def __init__(self, conn: ReferenceDSQL) -> None:
        self.conn = conn

    def connect(self) -> ReferenceDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


def test_reference_fakedb_group_coverage_resolves_through_shared_directory() -> None:
    """Self-test (add-user-groups, task 2.5): the reference-data fake answers
    the shared effective-coverage resolution (direct assignments ∪
    group-covered customers) as ``galaxy_common.directory`` issues it."""
    from galaxy_common import directory

    fake = ReferenceDSQL()
    fake.seed_customer_assignment("pm-1", "customer-a")
    fake.seed_group_membership("g-1", "pm-1")
    fake.seed_group_customers("g-1", ["customer-b"])
    provider = ReferenceProvider(fake)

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
    fake.seed_group_admin("g-1", "admin-1")
    assert directory.administered_group_ids("admin-1", provider=provider) == ["g-1"]
