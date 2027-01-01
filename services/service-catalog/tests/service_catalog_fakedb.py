"""Scripted/in-memory DSQL fakes for the service-catalog unit tests (test-only).

``ScriptedDB`` records every statement, answers by SQL fragment and tracks
commit/rollback per transaction (like ``galaxy_common.testing.FakeExecutor``);
``StoreDB`` additionally keeps ``INSERT … ON CONFLICT DO NOTHING`` rows so seed
idempotency can be asserted on the final row set.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

Handler = Callable[[tuple[Any, ...]], "Result | Sequence[Any] | int | None"]


class Result:
    def __init__(self, rows: Sequence[Sequence[Any]] = (), rowcount: int = 0) -> None:
        self._rows = [tuple(r) for r in rows]
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class ScriptedDB:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.committed: list[tuple[str, tuple[Any, ...]]] = []
        self.rolled_back: list[tuple[str, tuple[Any, ...]]] = []
        self._pending: list[tuple[str, tuple[Any, ...]]] = []
        self._in_tx = False
        self._handlers: list[tuple[str, list[Any]]] = []
        # add-user-groups (task 2.5): the four identity user-group tables and
        # the direct assignments, answered for the shared effective-coverage
        # resolution when no scripted handler matches.
        self.identity: dict[str, list[dict[str, Any]]] = {
            "identity_user_group": [],
            "identity_user_group_admin": [],
            "identity_user_group_member": [],
            "identity_user_group_customer": [],
            "identity_customer_assignment": [],
        }

    # -- scripting -------------------------------------------------------
    def on(self, fragment: str, *responses: Any) -> None:
        """Respond to statements containing ``fragment``; the last response repeats.

        A response is a ``Result``, rows (list of tuples), an int rowcount, an
        exception instance (raised) or a callable ``params -> response``.
        """
        self._handlers.append((fragment, list(responses)))

    # -- Executor protocol ----------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
        p = tuple(params) if params is not None else ()
        self.executed.append((sql, p))
        if self._in_tx:
            self._pending.append((sql, p))
        for fragment, queue in self._handlers:
            if fragment in sql:
                response = queue.pop(0) if len(queue) > 1 else queue[0]
                if callable(response):
                    response = response(p)
                if isinstance(response, BaseException):
                    raise response
                if isinstance(response, Result):
                    return response
                if isinstance(response, int):
                    return Result((), response)
                if response is None:
                    return Result()
                return Result(response, len(response))
        identity = self._identity_read(sql, p)
        if identity is not None:
            return identity
        return Result((), 1)

    # -- identity-directory reads (add-user-groups, task 2.5) -------------
    def _identity_read(self, sql: str, params: tuple[Any, ...]) -> Result | None:
        """Answer the effective-coverage reads ``galaxy_common.directory``
        issues: direct assignments ∪ group-covered customers (``UNION ALL`` +
        ``JOIN``), the ``ANY(%s)`` union for a program manager's supervised
        PMs, ``covers_customer`` and the administered-group ids."""
        if "identity_user_group_admin" in sql:
            user_id = str(params[0])
            rows = self.identity["identity_user_group_admin"]
            return Result(
                [
                    (row.get("group_id"),)
                    for row in rows
                    if str(row.get("user_id")) == user_id
                ]
            )
        if (
            "identity_user_group_member" not in sql
            or "identity_user_group_customer" not in sql
        ):
            return None
        if "LIMIT 1" in sql:
            # covers_customer: (user, customer, user, customer).
            user_id, customer_key, user_id_2, customer_key_2 = params
            if self._covers_direct(str(user_id), str(customer_key)) or (
                self._covers_group(str(user_id_2), str(customer_key_2))
            ):
                return Result([(1,)])
            return Result([])
        if "ANY(%s)" in sql:
            member_ids = {str(value) for value in params[0]}
            return Result(self._coverage_rows(member_ids))
        return Result(self._coverage_rows({str(params[0])}))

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

    def transaction(self) -> _Tx:
        return _Tx(self)

    # -- inspection ------------------------------------------------------
    def sql(self) -> list[str]:
        return [s for s, _ in self.executed]

    def index_of(self, fragment: str, start: int = 0) -> int:
        for i, (s, _) in enumerate(self.executed[start:], start):
            if fragment in s:
                return i
        raise AssertionError(f"no statement containing {fragment!r}")

    def writes(self) -> list[str]:
        return [
            s
            for s in self.sql()
            if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]


class _Tx:
    def __init__(self, db: ScriptedDB) -> None:
        self._db = db

    def __enter__(self) -> None:
        self._db._in_tx = True
        self._db._pending = []

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        db = self._db
        db._in_tx = False
        (db.rolled_back if exc_type else db.committed).extend(db._pending)
        db._pending = []


class Provider:
    def __init__(self, db: ScriptedDB) -> None:
        self.db = db

    def connect(self) -> ScriptedDB:
        return self.db


_INSERT = re.compile(
    r"INSERT INTO (\w+) \(([^)]*)\) VALUES \((.*?)\)\s*(ON CONFLICT DO NOTHING)?\s*$",
    re.DOTALL,
)
_ATTACH = re.compile(r"UPDATE service_catalog_spec SET fulfillment_pattern_id = %s")


class StoreDB(ScriptedDB):
    """Keeps inserted rows (``ON CONFLICT DO NOTHING`` by id) for seed tests."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: dict[str, dict[str, dict[str, Any]]] = {}

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
        p = tuple(params) if params is not None else ()
        self.executed.append((sql, p))
        if self._in_tx:
            self._pending.append((sql, p))
        m = _INSERT.match(sql.strip())
        if m:
            table, cols, vals, _ = m.groups()
            names = [c.strip() for c in cols.split(",")]
            exprs = [v.strip() for v in vals.split(",")]
            row: dict[str, Any] = {}
            i = 0
            for name, expr in zip(names, exprs, strict=True):
                if expr.startswith("%s"):
                    row[name] = p[i]
                    i += 1
                else:
                    row[name] = expr
            rows = self.tables.setdefault(table, {})
            if row["id"] in rows:
                return Result((), 0)
            rows[row["id"]] = row
            return Result((), 1)
        if _ATTACH.match(sql):
            spec = self.tables["service_catalog_spec"].get(p[1])
            if spec is not None and spec.get("fulfillment_pattern_id") is None:
                spec["fulfillment_pattern_id"] = p[0]
                return Result((), 1)
            return Result((), 0)
        identity = self._identity_read(sql, p)
        if identity is not None:
            return identity
        raise AssertionError(f"StoreDB: unsupported SQL {sql!r}")

    def snapshot(self) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            t: {k: dict(v) for k, v in rows.items()} for t, rows in self.tables.items()
        }


def test_scripted_db_group_coverage_resolves_through_shared_directory() -> None:
    """Self-test (add-user-groups, task 2.5): the scripted fake answers the
    shared effective-coverage resolution (direct assignments ∪ group-covered
    customers) as ``galaxy_common.directory`` issues it."""
    from galaxy_common import directory

    db = ScriptedDB()
    db.seed_customer_assignment("pm-1", "customer-a")
    db.seed_group_membership("g-1", "pm-1")
    db.seed_group_customers("g-1", ["customer-b"])
    provider = Provider(db)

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
    db.seed_group_admin("g-1", "admin-1")
    assert directory.administered_group_ids("admin-1", provider=provider) == ["g-1"]
