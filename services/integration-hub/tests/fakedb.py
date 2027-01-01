"""In-memory DSQL fake for the integration-hub tests (test-only).

Two layers in one fake, per the tasks' verify criteria:

1. **Read-your-writes row store** — understands the fixed SQL vocabulary
   :mod:`integration_hub.repository` issues (INSERT with ``%s``/``now()``/
   ``NULL`` values, SELECT with ``= %s`` / ``IS [NOT] NULL`` conditions,
   ``ORDER BY`` / ``LIMIT``/``OFFSET``, ``COUNT(*)``, ``COALESCE(MAX(...))``,
   UPDATE with ``col = %s`` / ``col = now()`` / ``col = col + 1`` sets, and
   the health due-query). Rows are dicts; SELECTs project to positional
   tuples in the requested column order (as psycopg does); jsonb columns are
   parsed from the ``json.dumps`` strings the repository binds.
2. **Snapshot isolation + commit-time OCC** (the service-catalog
   ``concurrentdb`` model, generalized): a transaction reads the state as of
   its start, buffers writes and applies them at commit; committing over a
   row another transaction committed in the meantime raises SQLSTATE
   ``40001`` (the DSQL OCC signal ``galaxy_common.db.is_retryable``
   recognises), a concurrent insert of the same key conflicts at commit
   (retryable), and a duplicate of a pre-existing key raises a 23505
   unique violation (non-retryable — the service maps it to 409). Named
   **interleave hooks** (``db.interleave(fragment, fn)``) run ``fn`` — the
   other unit of work, to completion — the first time a statement contains
   ``fragment``, which is how the activation-serialization test makes two
   concurrent activations interleave.

Every ``execute()`` is recorded (``db.executed``) so the parameter-binding
test can prove values never reach the SQL text.

This is a test helper, not shipped surface.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any

__all__ = ["FakeDSQL", "FakeProvider", "SerializationError", "UniqueViolationError"]


class SerializationError(Exception):
    """A DSQL OCC conflict (SQLSTATE 40001); retryable per ``is_retryable``."""

    sqlstate = "40001"


class UniqueViolationError(Exception):
    """A duplicate of a pre-existing key (SQLSTATE 23505); NOT retryable."""

    sqlstate = "23505"


class Result:
    """The ``Executor.execute`` result shape the repository expects."""

    def __init__(self, rows: Sequence[Sequence[Any]] = (), rowcount: int = 0) -> None:
        self._rows = [tuple(r) for r in rows]
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


def _now() -> datetime:
    return datetime.now(UTC)


#: Primary keys (the write-set key per table).
_PK: dict[str, tuple[str, ...]] = {
    "hub_system": ("id",),
    "hub_system_version": ("system_id", "version"),
    "hub_mapping": ("id", "version"),
    "hub_openapi": ("id",),
    "hub_caller": ("component",),
    # add-appointment-flowback (design › Data model › 1): the notification
    # audit + dedupe table and the component-prefixed outbox.
    "hub_notification": ("id",),
    "hub_outbox": ("id",),
    # The identity-access tables the delivered policy helper writes/reads
    # (Cedar deny/503 audit + the caller's assigned customers) — the hub's
    # management routes authorize through galaxy_common.policy.
    "identity_audit_entry": ("actor", "action", "target", "outcome", "correlation_id"),
    "identity_customer_assignment": ("user_id", "customer_key"),
    # add-user-groups (task 2.5): the four identity user-group tables.
    "identity_user_group": ("id",),
    "identity_user_group_admin": ("id",),
    "identity_user_group_member": ("id",),
    "identity_user_group_customer": ("id",),
    # add-capability-registry (design §3.1): capability routing tables.
    "hub_capability": ("id",),
    "hub_capability_adapter": ("id",),
    "hub_capability_route": ("id",),
    "hub_capability_route_version": ("route_id", "version"),
}

#: Unique constraints beyond the PK (enforced at commit).
_UNIQUE: dict[str, tuple[tuple[str, ...], ...]] = {
    "hub_openapi": (("system_id", "version"),),
}

#: Unique constraints whose violation is a **23505 unique violation** (not a
#: retryable conflict) — and whose columns follow Postgres/DSQL NULL semantics
#: (a row with any NULL in the key columns never collides: every rejected
#: delivery appends its own audit row, design › Data model › 1). The dedupe
#: triple is the hub_notification case (D4). Capability routing adds
#: ``UNIQUE(name)`` and ``UNIQUE(capability_name, priority)`` (design §3.1).
_UNIQUE_23505: dict[str, tuple[tuple[str, ...], ...]] = {
    "hub_notification": (("system_id", "external_ref", "notification_id"),),
    "hub_capability": (("name",),),
    "hub_capability_route": (("capability_name", "priority"),),
    # add-user-groups (task 2.5): the four identity user-group tables.
    "identity_user_group": (("name_normalized",),),
    "identity_user_group_admin": (("group_id", "user_id"),),
    "identity_user_group_member": (("group_id", "user_id"),),
    "identity_user_group_customer": (("group_id", "customer_key"),),
}

#: The jsonb columns (the repository binds ``json.dumps`` strings; the fake
#: parses them back so a SELECT returns a Python object, as the connector does).
_JSONB: dict[str, frozenset[str]] = {
    "hub_system": frozenset(
        {
            "auth",
            "callback",
            "timeouts",
            "retry",
            "rate_limit",
            "operations",
            "health",
            "queue",
            "inbound",
        }
    ),
    "hub_system_version": frozenset({"snapshot", "changed_fields"}),
    # add-appointment-flowback: the outbox envelope (the sweeper reads it).
    "hub_outbox": frozenset({"payload"}),
    # add-capability-registry: opaque route conditions + immutable version
    # snapshot/changed_fields (never filtered or indexed).
    "hub_capability_route": frozenset({"conditions"}),
    "hub_capability_route_version": frozenset({"snapshot", "changed_fields"}),
}

#: Column defaults from the DDL (``DEFAULT`` clauses), applied on insert —
#: a callable is evaluated per insert (``now()``).
_DEFAULTS: dict[str, dict[str, Any]] = {
    "hub_system": {
        "health_status": "unknown",
        "health_checked_at": None,
        "current_version": 1,
        "created_at": _now,
        "updated_at": _now,
        "deleted_at": None,
    },
    "hub_system_version": {"created_at": _now},
    "hub_mapping": {"created_at": _now, "activated_at": None, "retired_at": None},
    "hub_openapi": {"id": lambda: str(uuid.uuid4()), "created_at": _now},
    "hub_caller": {"enabled": True, "created_at": _now, "updated_at": _now},
    # add-appointment-flowback (design › Data model › 1 DDL defaults).
    "hub_notification": {"id": lambda: str(uuid.uuid4()), "received_at": _now},
    "hub_outbox": {"created_at": _now, "published_at": None},
    # add-capability-registry (design §3.1 DDL defaults).
    "hub_capability": {
        "id": lambda: str(uuid.uuid4()),
        "created_at": _now,
        "updated_at": _now,
    },
    "hub_capability_adapter": {"id": lambda: str(uuid.uuid4()), "created_at": _now},
    "hub_capability_route": {
        "id": lambda: str(uuid.uuid4()),
        "effective_to": None,
        "conditions": dict,
        "current_version": 1,
        "created_at": _now,
        "updated_at": _now,
    },
    "hub_capability_route_version": {
        "changed_fields": list,
        "created_at": _now,
    },
    # add-user-groups (task 2.5): the four identity user-group tables.
    "identity_user_group": {
        "created_at": _now,
        "updated_at": _now,
    },
    "identity_user_group_admin": {
        "id": lambda: str(uuid.uuid4()),
        "created_at": _now,
    },
    "identity_user_group_member": {
        "id": lambda: str(uuid.uuid4()),
        "added_at": _now,
    },
    "identity_user_group_customer": {
        "id": lambda: str(uuid.uuid4()),
        "added_at": _now,
    },
}

_INSERT_RE = re.compile(
    r"INSERT INTO (?P<table>\w+)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<vals>.+)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+(?P<table>\w+)(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MAX_RE = re.compile(
    r"SELECT\s+COALESCE\(MAX\((?P<col>\w+)\),\s*0\)\s+FROM\s+(?P<table>\w+)"
    r"\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+ORDER\s+BY\s+(?P<order>.+?))?"
    r"(?P<limit>\s+LIMIT\s+%s\s+OFFSET\s+%s)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_RE = re.compile(
    r"UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: The health due-query (design §6) — special-cased: its WHERE carries an
#: OR over a jsonb-derived interval the generic condition parser does not model.
_HEALTH_DUE_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+hub_system\s+WHERE\s+deleted_at\s+IS\s+NULL\s+"
    r"AND\s+\(health_checked_at\s+IS\s+NULL\s+OR\s+health_checked_at\s*\+\s*"
    r"make_interval\(mins\s*=>\s*\(health\s*->>\s*'intervalMinutes'\)::int\)\s*<=\s*%s\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_WHERE_COND_RE = re.compile(
    r"(?P<col>\w+)\s*(?:(?P<op>=|>=|<=|<>|>|<)\s*%s|IS\s+(?P<not>NOT\s+)?NULL)",
    re.IGNORECASE,
)
#: The effective-dated route lookup (add-capability-registry, design §4.1):
#: the half-open window predicate has an OR over the nullable ``effective_to``
#: that the generic condition parser does not model, so the exact repository
#: statement shape is recognised here.
_EFFECTIVE_ROUTES_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+hub_capability_route\s+"
    r"WHERE\s+capability_name\s*=\s*%s\s+AND\s+effective_from\s*<=\s*%s\s+"
    r"AND\s+\(effective_to\s+IS\s+NULL\s+OR\s+%s\s*<\s*effective_to\)\s+"
    r"ORDER\s+BY\s+priority\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _as_utc(value: Any) -> Any:
    """Normalize a datetime to UTC for comparisons (naive is assumed UTC)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    return value


def _key(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row[col] for col in _PK[table])


def _with_defaults(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Apply the DDL column defaults for columns the insert did not supply."""
    out = dict(row)
    for col, default in _DEFAULTS.get(table, {}).items():
        if col not in out:
            out[col] = default() if callable(default) else default
    return out


def _decode(table: str, column: str, value: Any) -> Any:
    """Apply the connector's jsonb decoding to a bound parameter."""
    if column in _JSONB.get(table, frozenset()) and isinstance(value, str):
        return json.loads(value)
    return value


def _sort_key(value: Any) -> tuple[int, object]:
    if isinstance(value, datetime):
        return (1, value.timestamp())
    if isinstance(value, (int, float)):
        return (0, value)
    return (2, str(value))


class _Tx:
    """One transaction: the snapshot and the buffered writes."""

    def __init__(self, db: FakeDSQL) -> None:
        self.db = db
        self.snapshot: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {}
        #: ``(table, key) -> ("insert"|"update", row)``
        self.writes: dict[tuple[str, tuple[Any, ...]], tuple[str, dict[str, Any]]] = {}
        self.inserts: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def visible_table(self, table: str) -> dict[tuple[Any, ...], dict[str, Any]]:
        """The whole table as this transaction sees it (snapshot + own writes)."""
        rows = dict(self.snapshot.get(table, {}))
        for (t, key), (_op, row) in self.writes.items():
            if t == table:
                rows[key] = row
        return rows


_CURRENT_TX: ContextVar[_Tx | None] = ContextVar("fake_tx", default=None)


class FakeDSQL:
    """The row-store fake. See the module docstring."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {
            name: {} for name in _PK
        }
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self.conflicts = 0  # commits that raised 40001 (assertions)
        self._hooks: list[tuple[str, Callable[[], None], bool]] = []

    # -- test knobs -----------------------------------------------------------
    def interleave(self, fragment: str, fn: Callable[[], None]) -> None:
        """Run ``fn`` once, the first time a statement contains ``fragment``."""
        self._hooks.append((fragment, fn, False))

    def seed(self, table: str, row: dict[str, Any]) -> None:
        """Insert a row directly (test setup; bypasses transactions)."""
        decoded = {col: _decode(table, col, value) for col, value in row.items()}
        self.tables.setdefault(table, {})[_key(table, decoded)] = _with_defaults(
            table, decoded
        )

    def seed_group(self, group_id: str, *, name: str | None = None) -> None:
        """Seed an ``identity_user_group`` parent row (test setup)."""
        display = name or f"Group {group_id}"
        self.seed(
            "identity_user_group",
            {
                "id": group_id,
                "name": display,
                "name_normalized": display.casefold(),
            },
        )

    def seed_group_admin(self, group_id: str, user_id: str) -> None:
        """Seed an ``identity_user_group_admin`` row (group-admin authority)."""
        self.seed_group(group_id)
        self.seed(
            "identity_user_group_admin",
            {"id": str(uuid.uuid4()), "group_id": group_id, "user_id": user_id},
        )

    def seed_group_membership(self, group_id: str, user_id: str) -> None:
        """Seed an ``identity_user_group_member`` row (the user joins group)."""
        self.seed_group(group_id)
        self.seed(
            "identity_user_group_member",
            {"id": str(uuid.uuid4()), "group_id": group_id, "user_id": user_id},
        )

    def seed_group_customers(self, group_id: str, customer_keys: Sequence[str]) -> None:
        """Seed the group's ``identity_user_group_customer`` rows."""
        self.seed_group(group_id)
        for customer_key in customer_keys:
            self.seed(
                "identity_user_group_customer",
                {
                    "id": str(uuid.uuid4()),
                    "group_id": group_id,
                    "customer_key": customer_key,
                },
            )

    def seed_customer_assignment(self, user_id: str, customer_key: str) -> None:
        """Seed a direct ``identity_customer_assignment`` row."""
        self.seed(
            "identity_customer_assignment",
            {"user_id": user_id, "customer_key": customer_key},
        )

    # -- Executor protocol ------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
        p = tuple(params) if params is not None else ()
        self.executed.append((sql, p))
        # Named interleave points fire FIRST (before the statement's effect),
        # so the other unit of work runs while this transaction is mid-flight.
        for index, (fragment, fn, fired) in enumerate(self._hooks):
            if not fired and fragment in sql:
                self._hooks[index] = (fragment, fn, True)
                fn()
                break
        tx = _CURRENT_TX.get()
        if tx is None:
            # Non-transactional read (autocommit SELECT/COUNT/MAX in tests):
            # an ephemeral snapshot of the committed state; buffered writes
            # (none expected here) are discarded.
            tx = _Tx(self)
            tx.snapshot = copy.deepcopy(self.tables)
        return self._dispatch(sql, p, tx)

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)

    # -- commit ---------------------------------------------------------------
    def _commit(self, tx: _Tx) -> None:
        # 1. Write-write overlap: every written key must still match the snapshot.
        for table, key in tx.writes:
            committed = self.tables[table].get(key)
            snap = tx.snapshot.get(table, {}).get(key)
            if committed != snap:
                self.conflicts += 1
                raise SerializationError(f"write-write conflict on {table}/{key}")
        # 2. Inserts: a duplicate of a PRE-EXISTING key is a 23505 unique
        #    violation (non-retryable — the service maps it to 409); a key
        #    that appeared after the snapshot is a concurrent insert
        #    (retryable — the loser retries and recomputes).
        for table, key, row in tx.inserts:
            if key in tx.snapshot.get(table, {}):
                raise UniqueViolationError(f"duplicate key on {table}/{key}")
            if key in self.tables[table]:
                self.conflicts += 1
                raise SerializationError(f"concurrent insert on {table}/{key}")
            # 23505 unique constraints with Postgres NULL semantics (the
            # dedupe triple): a collision with a COMMITTED row is a unique
            # violation (non-retryable — the service takes the dedupe-hit
            # branch); rows carrying NULL in a key column never collide.
            for columns in _UNIQUE_23505.get(table, ()):
                if any(row.get(col) is None for col in columns):
                    continue
                for other in self.tables[table].values():
                    if all(other.get(col) == row.get(col) for col in columns):
                        raise UniqueViolationError(
                            f"duplicate key value violates unique constraint "
                            f"{table}{columns}"
                        )
            for columns in _UNIQUE.get(table, ()):
                for other in self.tables[table].values():
                    if _key(table, other) == key:
                        continue
                    if all(other.get(c) == row.get(c) for c in columns):
                        self.conflicts += 1
                        raise SerializationError(
                            f"unique violation on commit: {table}{columns}"
                        )
        # 2b. Unique constraints on UPDATEs (add-capability-registry): a PATCH
        #     that moves a route priority onto another rule's priority is a
        #     non-retryable 23505 (the service maps it to 409). The row itself
        #     is excluded (as Postgres does).
        for (table, key), (op, row) in tx.writes.items():
            if op != "update":
                continue
            for columns in _UNIQUE_23505.get(table, ()):
                if any(row.get(col) is None for col in columns):
                    continue
                for other_key, other in self.tables[table].items():
                    if other_key == key:
                        continue
                    if all(other.get(col) == row.get(col) for col in columns):
                        raise UniqueViolationError(
                            f"duplicate key value violates unique constraint "
                            f"{table}{columns}"
                        )
        # 3. Apply the buffered writes.
        for (table, key), (_op, row) in tx.writes.items():
            self.tables[table][key] = row

    # -- statement dispatch ------------------------------------------------------
    def _dispatch(self, sql: str, p: tuple[Any, ...], tx: _Tx) -> Result:
        coverage = self._identity_coverage(sql, p, tx)
        if coverage is not None:
            return coverage
        effective = _EFFECTIVE_ROUTES_RE.match(sql)
        if effective:
            return self._effective_routes(effective, p, tx)
        health = _HEALTH_DUE_RE.match(sql)
        if health:
            return self._health_due(health, p, tx)
        insert = _INSERT_RE.match(sql)
        if insert:
            return self._insert(insert, p, tx)
        count = _COUNT_RE.match(sql)
        if count:
            return self._count(count, p, tx)
        maximum = _MAX_RE.match(sql)
        if maximum:
            return self._max(maximum, p, tx)
        update = _UPDATE_RE.match(sql)
        if update:
            return self._update(update, p, tx)
        select = _SELECT_RE.match(sql)
        if select:
            return self._select(select, p, tx)
        raise AssertionError(f"FakeDSQL: unsupported SQL {sql!r}")

    # -- identity-directory reads (add-user-groups, task 2.5) ---------------
    def _identity_coverage(
        self, sql: str, p: tuple[Any, ...], tx: _Tx
    ) -> Result | None:
        """Answer the effective-coverage reads ``galaxy_common.directory``
        issues: direct assignments ∪ group-covered customers (``UNION ALL`` +
        ``JOIN``), the ``ANY(%s)`` union for a program manager's supervised
        PMs, ``covers_customer`` and the administered-group ids."""
        if "identity_user_group_admin" in sql:
            user_id = str(p[0])
            admin_rows = tx.visible_table("identity_user_group_admin").values()
            return Result(
                [
                    (row.get("group_id"),)
                    for row in admin_rows
                    if str(row.get("user_id")) == user_id
                ]
            )
        if (
            "identity_user_group_member" not in sql
            or "identity_user_group_customer" not in sql
        ):
            return None
        assignments = list(tx.visible_table("identity_customer_assignment").values())
        members = list(tx.visible_table("identity_user_group_member").values())
        customers = list(tx.visible_table("identity_user_group_customer").values())
        if "LIMIT 1" in sql:
            # covers_customer: (user, customer, user, customer).
            user_id, customer_key, user_id_2, customer_key_2 = p
            direct = any(
                str(row.get("user_id")) == str(user_id)
                and str(row.get("customer_key")) == str(customer_key)
                for row in assignments
            )
            covered = self._group_covers(
                members, customers, str(user_id_2), str(customer_key_2)
            )
            return Result([(1,)] if direct or covered else [])
        if "ANY(%s)" in sql:
            user_ids = {str(value) for value in p[0]}
        else:
            user_ids = {str(p[0])}
        rows: list[tuple[Any, ...]] = [
            (row.get("customer_key"),)
            for row in assignments
            if str(row.get("user_id")) in user_ids
        ]
        group_ids = [
            str(member.get("group_id"))
            for member in members
            if str(member.get("user_id")) in user_ids
        ]
        for group_id in group_ids:
            for customer in customers:
                if str(customer.get("group_id")) == group_id:
                    rows.append((customer.get("customer_key"),))
        return Result(rows)

    @staticmethod
    def _group_covers(
        members: list[dict[str, Any]],
        customers: list[dict[str, Any]],
        user_id: str,
        customer_key: str,
    ) -> bool:
        return any(
            str(member.get("user_id")) == user_id
            and str(member.get("group_id")) == str(customer.get("group_id"))
            and str(customer.get("customer_key")) == customer_key
            for member in members
            for customer in customers
        )

    # -- helpers -----------------------------------------------------------
    def _conditions(
        self, where: str, p: tuple[Any, ...]
    ) -> tuple[list[tuple[str, str, Any]], int]:
        """Parse an AND-joined WHERE; returns [(col, op, value)] + param cursor."""
        conditions: list[tuple[str, str, Any]] = []
        idx = 0
        for clause in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
            match = _WHERE_COND_RE.search(clause)
            assert match is not None, f"FakeDSQL: unsupported condition {clause!r}"
            col = match.group("col")
            if match.group("op") is not None:
                conditions.append((col, match.group("op"), p[idx]))
                idx += 1
            elif match.group("not"):
                conditions.append((col, "IS NOT NULL", None))
            else:
                conditions.append((col, "IS NULL", None))
        return conditions, idx

    @staticmethod
    def _matches(row: dict[str, Any], conditions: list[tuple[str, str, Any]]) -> bool:
        for col, op, value in conditions:
            current = row.get(col)
            if op == "=":
                if current != value and str(current) != str(value):
                    return False
            elif op == "IS NULL":
                if current is not None:
                    return False
            elif op == "IS NOT NULL":
                if current is None:
                    return False
            else:  # pragma: no cover — the hub SQL uses only = / IS [NOT] NULL
                raise AssertionError(f"FakeDSQL: unsupported operator {op!r}")
        return True

    # -- INSERT --------------------------------------------------------------
    def _insert(self, match: re.Match[str], p: tuple[Any, ...], tx: _Tx) -> Result:
        table = match.group("table")
        columns = [c.strip() for c in match.group("cols").split(",")]
        values: list[Any] = []
        idx = 0
        for token in (v.strip() for v in match.group("vals").split(",")):
            if token == "%s":
                values.append(_decode(table, columns[idx], p[idx]))
                idx += 1
            elif token.lower() == "now()":
                values.append(_now())
            elif token.upper() == "NULL":
                values.append(None)
            else:
                raise AssertionError(f"FakeDSQL: unsupported INSERT value {token!r}")
        assert idx == len(p), f"FakeDSQL: {table} INSERT bound {idx} of {len(p)}"
        row = _with_defaults(table, dict(zip(columns, values, strict=True)))
        key = _key(table, row)
        tx.writes[(table, key)] = ("insert", row)
        tx.inserts.append((table, key, row))
        return Result([], rowcount=1)

    # -- SELECT --------------------------------------------------------------
    def _select(self, match: re.Match[str], p: tuple[Any, ...], tx: _Tx) -> Result:
        table = match.group("table")
        columns = [c.strip() for c in match.group("cols").split(",")]
        rows = list(tx.visible_table(table).values())
        idx = 0
        where = match.group("where")
        if where:
            conditions, idx = self._conditions(where, p)
            rows = [row for row in rows if self._matches(row, conditions)]
        order = match.group("order")
        if order:
            for spec in reversed([o.strip() for o in order.split(",")]):
                desc = spec.upper().endswith("DESC")
                col = spec.split()[0]
                rows.sort(key=lambda r: _sort_key(r.get(col)), reverse=desc)
        if match.group("limit"):
            limit, offset = p[idx], p[idx + 1]
            rows = rows[int(offset) : int(offset) + int(limit)]
        return Result([tuple(row.get(col) for col in columns) for row in rows])

    def _count(self, match: re.Match[str], p: tuple[Any, ...], tx: _Tx) -> Result:
        table = match.group("table")
        rows = list(tx.visible_table(table).values())
        where = match.group("where")
        if where:
            conditions, _ = self._conditions(where, p)
            rows = [row for row in rows if self._matches(row, conditions)]
        return Result([(len(rows),)])

    def _max(self, match: re.Match[str], p: tuple[Any, ...], tx: _Tx) -> Result:
        table = match.group("table")
        col = match.group("col")
        rows = list(tx.visible_table(table).values())
        conditions, _ = self._conditions(match.group("where"), p)
        rows = [row for row in rows if self._matches(row, conditions)]
        values: list[int] = [
            int(v) for v in (row.get(col) for row in rows) if v is not None
        ]
        return Result([(max(values) if values else 0,)])

    def _effective_routes(
        self, match: re.Match[str], p: tuple[Any, ...], tx: _Tx
    ) -> Result:
        """The half-open window lookup: ``effective_from <= instant <
        effective_to`` (open-ended when ``effective_to`` is NULL), ordered by
        ``priority`` (design §4.1)."""
        columns = [c.strip() for c in match.group("cols").split(",")]
        capability_name, instant_raw, instant_again = p
        instant = _as_utc(instant_raw)
        assert isinstance(instant, datetime)
        assert instant == _as_utc(instant_again)
        rows: list[dict[str, Any]] = []
        for row in tx.visible_table("hub_capability_route").values():
            if row.get("capability_name") != capability_name:
                continue
            start = _as_utc(row.get("effective_from"))
            end = _as_utc(row.get("effective_to"))
            if start is None or not (start <= instant):
                continue
            if end is not None and not (instant < end):
                continue
            rows.append(row)
        rows.sort(key=lambda r: _sort_key(r.get("priority")))
        return Result([tuple(row.get(col) for col in columns) for row in rows])

    def _health_due(self, match: re.Match[str], p: tuple[Any, ...], tx: _Tx) -> Result:
        columns = [c.strip() for c in match.group("cols").split(",")]
        now = p[0]
        assert isinstance(now, datetime)
        rows: list[dict[str, Any]] = []
        for row in tx.visible_table("hub_system").values():
            if row.get("deleted_at") is not None:
                continue
            checked = row.get("health_checked_at")
            if checked is None:
                rows.append(row)
                continue
            interval = int((row.get("health") or {}).get("intervalMinutes", 5))
            if checked + timedelta(minutes=interval) <= now:
                rows.append(row)
        return Result([tuple(row.get(col) for col in columns) for row in rows])

    # -- UPDATE ----------------------------------------------------------------
    def _update(self, match: re.Match[str], p: tuple[Any, ...], tx: _Tx) -> Result:
        table = match.group("table")
        parsed_sets: list[tuple[str, str, Any]] = []
        idx = 0
        for spec in (s.strip() for s in match.group("sets").split(",")):
            col, _, rhs = spec.partition("=")
            col = col.strip()
            rhs = rhs.strip()
            if rhs == "%s":
                parsed_sets.append((col, "param", _decode(table, col, p[idx])))
                idx += 1
            elif rhs.lower() == "now()":
                parsed_sets.append((col, "now", None))
            elif rhs.lower() == "null":
                parsed_sets.append((col, "null", None))
            else:
                m = re.match(r"^(\w+)\s*\+\s*(\d+)$", rhs)
                assert m is not None, f"FakeDSQL: unsupported SET {spec!r}"
                parsed_sets.append((col, "incr", (m.group(1), int(m.group(2)))))
        conditions, consumed = self._conditions(match.group("where"), p[idx:])
        assert idx + consumed == len(p), (
            f"FakeDSQL: {table} UPDATE bound {idx + consumed} of {len(p)}"
        )
        rowcount = 0
        for key, row in list(tx.visible_table(table).items()):
            if not self._matches(row, conditions):
                continue
            updated = dict(row)
            for col, kind, value in parsed_sets:
                if kind == "param":
                    updated[col] = value
                elif kind == "now":
                    updated[col] = _now()
                elif kind == "null":
                    updated[col] = None
                elif kind == "incr":
                    source, delta = value
                    updated[col] = int(row.get(source, 0)) + delta
            tx.writes[(table, key)] = ("update", updated)
            rowcount += 1
        return Result([], rowcount=rowcount)


class _FakeTransaction:
    """The ``conn.transaction()`` context manager with commit-time OCC."""

    def __init__(self, db: FakeDSQL) -> None:
        self._db = db
        self._tx: _Tx | None = None
        self._token: Any = None

    def __enter__(self) -> FakeDSQL:
        tx = _Tx(self._db)
        tx.snapshot = copy.deepcopy(self._db.tables)
        self._tx = tx
        self._token = _CURRENT_TX.set(tx)
        return self._db

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _CURRENT_TX.reset(self._token)
        tx = self._tx
        self._tx = None
        if exc_type is None and tx is not None:
            self._db._commit(tx)


class FakeProvider:
    """``galaxy_common.db.ConnectionProvider`` over a :class:`FakeDSQL`."""

    def __init__(self, db: FakeDSQL) -> None:
        self.db = db

    def connect(self) -> FakeDSQL:
        return self.db

    def invalidate(self, conn: FakeDSQL) -> None:  # pragma: no cover
        pass


def test_fakedb_group_coverage_resolves_through_shared_directory() -> None:
    """Self-test (add-user-groups, task 2.5): the hub fake answers the shared
    effective-coverage resolution (direct assignments ∪ group-covered
    customers) as ``galaxy_common.directory`` issues it."""
    from galaxy_common import directory

    conn = FakeDSQL()
    conn.seed(
        "identity_customer_assignment",
        {"user_id": "pm-1", "customer_key": "customer-a"},
    )
    conn.seed_group_membership("g-1", "pm-1")
    conn.seed_group_customers("g-1", ["customer-b"])
    provider = FakeProvider(conn)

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
