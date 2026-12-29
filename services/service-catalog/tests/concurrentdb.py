"""A DSQL fake with snapshot isolation, commit-time OCC and interleave hooks
(test-only; design › Guard rows and the concurrency test spec).

The CT-1…CT-7 concurrency tests (tasks 7.3/7.4) need a database fake that
models the two properties the guard-row design depends on:

* **Snapshot isolation** — a transaction reads the state as of its start;
  writes are buffered and applied at commit;
* **Write-write conflict** — committing over a row another transaction
  committed in the meantime raises SQLSTATE ``40001`` (the DSQL OCC signal
  ``galaxy_common.db.is_retryable`` recognises), and a concurrent insert of
  the same unique key conflicts at commit (the loser retries and recomputes,
  design CT-4).

On top of that it exposes the two knobs the design names for the tests:

* **named interleave points** — ``db.interleave(fragment, fn)`` runs ``fn``
  (the other unit of work, to completion) the first time any transaction
  executes a statement containing ``fragment``;
* **suppression** — ``db.suppress(fragment)`` turns matching statements into
  no-ops, so a mutation check can remove a guard write (CT-1) and prove the
  test detects the missing invariant;
* ``always_conflict`` raises ``40001`` on every commit (CT-6).

The fake interprets the **fixed SQL literals** of
:mod:`service_catalog.repository` and :mod:`service_catalog.registry_repository`
(matched exactly, or by prefix for the parameterised list/count queries), so the
real work functions — and therefore the real guard-write order — run against it.

The registry vocabulary (add-archetype-registry task 5.10) adds the three
registry definition tables plus ``service_catalog_registry_guard`` (PK
``guard_key``; the F-1 write-skew serializer) and their unique constraints
(``code`` on archetype/modifier, ``(archetype_id, position)`` on variants).
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg.errors
from galaxy_common.db import update_from

from service_catalog import registry_repository as reg_repo
from service_catalog import repository as repo

__all__ = ["ConcurrentDB", "ConcurrentProvider", "SerializationError"]


class SerializationError(Exception):
    """A DSQL OCC conflict (SQLSTATE 40001); retryable per ``is_retryable``."""

    sqlstate = "40001"


class Result:
    """The ``Executor.execute`` result shape the repository expects."""

    def __init__(self, rows: Sequence[Sequence[Any]] = (), rowcount: int = 0) -> None:
        self._rows = [tuple(r) for r in rows]
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


#: Unique constraints enforced at commit time (design rc-7 / G1).
_UNIQUE: dict[str, tuple[tuple[str, ...], ...]] = {
    "service_catalog_spec": (("family_key", "version_number"),),
    "service_catalog_pattern": (("spec_id", "version_number"),),
    "service_catalog_rule": (("product_spec_id", "version_number", "environment"),),
    "service_catalog_rule_head": (("product_spec_id", "environment"),),
    "service_catalog_dry_run": (("pattern_id", "content_sha256"),),
    "service_catalog_archetype": (("code",),),
    "service_catalog_archetype_variant": (("archetype_id", "position"),),
    "service_catalog_modifier": (("code",),),
}

#: Primary keys (the write-set key per table). A tuple value means a composite
#: key; ``_row_key`` joins the parts with ``:``.
_PK: dict[str, str | tuple[str, ...]] = {
    "service_catalog_spec": "id",
    "service_catalog_characteristic": "id",
    "service_catalog_pattern": "id",
    "service_catalog_dry_run": "id",
    "service_catalog_rule": "id",
    "service_catalog_rule_target": "id",
    "service_catalog_rule_head": ("product_spec_id", "environment"),
    "service_catalog_audit_record": "id",
    "service_catalog_outbox": "id",
    "service_catalog_archetype": "id",
    "service_catalog_archetype_variant": "id",
    "service_catalog_modifier": "id",
    "service_catalog_registry_guard": "guard_key",
}


def _now() -> datetime:
    return datetime.now(UTC)


class _Tx:
    """One transaction: the snapshot, the buffered writes and the inserts."""

    def __init__(self, db: ConcurrentDB) -> None:
        self.db = db
        self.snapshot: dict[str, dict[str, dict[str, Any]]] = {}
        #: ``(table, key) -> ("insert"|"update"|"delete", row|None)``
        self.writes: dict[tuple[str, str], tuple[str, dict[str, Any] | None]] = {}
        self.inserts: list[tuple[str, str, dict[str, Any]]] = []

    # -- visibility ---------------------------------------------------------
    def visible_row(self, table: str, key: str) -> dict[str, Any] | None:
        """The row this transaction sees: its own buffered write, else the snapshot."""
        entry = self.writes.get((table, key))
        if entry is not None:
            return entry[1]
        return self.snapshot.get(table, {}).get(key)

    def visible_table(self, table: str) -> dict[str, dict[str, Any]]:
        """The whole table as this transaction sees it (snapshot + own writes)."""
        rows = dict(self.snapshot.get(table, {}))
        for (t, key), (op, row) in self.writes.items():
            if t != table:
                continue
            if op == "delete":
                rows.pop(key, None)
            else:
                rows[key] = row  # type: ignore[assignment]
        return rows

    # -- writes ---------------------------------------------------------------
    def buffer(self, table: str, key: str, op: str, row: dict[str, Any] | None) -> None:
        self.writes[(table, key)] = (op, row)
        if op == "insert":
            assert row is not None
            self.inserts.append((table, key, row))


class ConcurrentDB:
    """The row-store fake. See the module docstring."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, dict[str, Any]]] = {name: {} for name in _PK}
        self._hooks: list[tuple[str, Callable[[], None], bool]] = []
        self._suppress: list[str] = []
        self.always_conflict = False
        self.conflicts = 0  # how many commits raised 40001 (assertions)

    # -- test knobs -----------------------------------------------------------
    def interleave(self, fragment: str, fn: Callable[[], None]) -> None:
        """Run ``fn`` once, the first time a statement contains ``fragment``."""
        self._hooks.append((fragment, fn, False))

    def suppress(self, fragment: str) -> None:
        """Make statements containing ``fragment`` no-ops (mutation checks)."""
        self._suppress.append(fragment)

    def seed(self, table: str, key: str, row: dict[str, Any]) -> None:
        """Insert a row directly (test setup; bypasses transactions)."""
        self.tables.setdefault(table, {})[key] = row

    # -- Executor protocol ------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
        p = tuple(params) if params is not None else ()
        # Named interleave points fire FIRST (before the statement's effect),
        # so the other unit of work runs while this transaction is mid-flight.
        for fragment, fn, fired in self._hooks:
            if not fired and fragment in sql:
                # Mark fired BEFORE running fn so a nested transaction cannot
                # re-trigger the same hook.
                for i, (f, _, _) in enumerate(self._hooks):
                    if f is fragment:
                        self._hooks[i] = (f, fn, True)
                fn()
                break
        # Suppression (mutation checks): the statement still runs — its reads
        # and result stand — but its WRITE effect is discarded, simulating a
        # guard write that was never issued (CT-1 mutation check).
        suppressed = any(fragment in sql for fragment in self._suppress)
        tx = _CURRENT_TX[0]
        before_writes = set(tx.writes) if (suppressed and tx is not None) else None
        before_inserts = len(tx.inserts) if (suppressed and tx is not None) else 0
        result = self._dispatch(sql, p)
        if suppressed and tx is not None and before_writes is not None:
            for key in set(tx.writes) - before_writes:
                del tx.writes[key]
            tx.inserts = tx.inserts[:before_inserts]
        return result

    # -- statement dispatch ------------------------------------------------------
    def _dispatch(self, sql: str, p: tuple[Any, ...]) -> Result:
        # Exact-match single-row statements first (the list SQL is a prefix of
        # the select-by-id SQL).
        exact = _EXACT.get(sql)
        if exact is not None:
            return exact(self, p)
        if sql.startswith(repo._SPEC_COUNT):
            return self._list(
                p,
                "service_catalog_spec",
                _SPEC_COLUMNS,
                repo._SPEC_CONDITIONS,
                repo._SPEC_CONDITION_ORDER,
                count=True,
            )
        if sql.startswith(repo._SPEC_LIST):
            return self._list(
                p,
                "service_catalog_spec",
                _SPEC_COLUMNS,
                repo._SPEC_CONDITIONS,
                repo._SPEC_CONDITION_ORDER,
                count=False,
            )
        if sql.startswith(repo._PATTERN_COUNT):
            return self._list(
                p,
                "service_catalog_pattern",
                _PATTERN_COLUMNS,
                repo._PATTERN_CONDITIONS,
                repo._PATTERN_CONDITION_ORDER,
                count=True,
            )
        if sql.startswith(repo._PATTERN_LIST):
            return self._list(
                p,
                "service_catalog_pattern",
                _PATTERN_COLUMNS,
                repo._PATTERN_CONDITIONS,
                repo._PATTERN_CONDITION_ORDER,
                count=False,
            )
        if sql.startswith(repo._RULE_COUNT):
            return self._list(
                p,
                "service_catalog_rule",
                _RULE_COLUMNS,
                repo._RULE_CONDITIONS,
                repo._RULE_CONDITION_ORDER,
                count=True,
            )
        if sql.startswith(repo._RULE_LIST):
            return self._list(
                p,
                "service_catalog_rule",
                _RULE_COLUMNS,
                repo._RULE_CONDITIONS,
                repo._RULE_CONDITION_ORDER,
                count=False,
            )
        # -- registry definition collection reads (list + filtered COUNT) ----
        if sql.startswith("SELECT COUNT(*) FROM service_catalog_archetype"):
            return self._list(
                p,
                "service_catalog_archetype",
                _ARCHETYPE_COLUMNS,
                _REGISTRY_CONDITIONS,
                _REGISTRY_CONDITION_ORDER,
                count=True,
            )
        if sql.startswith(_ARCHETYPE_LIST_PREFIX):
            return self._list(
                p,
                "service_catalog_archetype",
                _ARCHETYPE_COLUMNS,
                _REGISTRY_CONDITIONS,
                _REGISTRY_CONDITION_ORDER,
                count=False,
            )
        if sql.startswith("SELECT COUNT(*) FROM service_catalog_modifier"):
            return self._list(
                p,
                "service_catalog_modifier",
                _MODIFIER_COLUMNS,
                _REGISTRY_CONDITIONS,
                _REGISTRY_CONDITION_ORDER,
                count=True,
            )
        if sql.startswith(_MODIFIER_LIST_PREFIX):
            return self._list(
                p,
                "service_catalog_modifier",
                _MODIFIER_COLUMNS,
                _REGISTRY_CONDITIONS,
                _REGISTRY_CONDITION_ORDER,
                count=False,
            )
        # -- policy helper (identity assignment lookup / deny audit) --------
        if "identity_customer_assignment" in sql:
            return Result()
        if sql.lower().startswith("insert into identity_audit_entry"):
            return Result(rowcount=1)
        if sql.startswith("INSERT INTO service_catalog_outbox"):
            return _insert_outbox(self, p)
        if sql.startswith("INSERT INTO service_catalog_audit_record"):
            return _insert_audit(self, p)
        raise AssertionError(f"ConcurrentDB: unsupported SQL {sql!r}")

    # -- shared helpers -----------------------------------------------------------
    def _list(
        self,
        p: tuple[Any, ...],
        table: str,
        columns: tuple[str, ...],
        conditions: dict[str, str],
        order: tuple[str, ...],
        *,
        count: bool,
    ) -> Result:
        # The caller's transaction and SQL text are stashed by the connection
        # for the duration of one execute() call.
        tx = _CURRENT_TX[0]
        assert tx is not None
        sql = _CURRENT_SQL[0]
        rows = list(tx.visible_table(table).values())
        present = [key for key in order if conditions[key] in sql]
        values = rows
        for key in present:
            value = p[present.index(key)]
            values = [row for row in values if row.get(key) == value]
        if count:
            return Result([(len(values),)])
        values.sort(key=lambda row: (row.get("created_at"), row.get("id")))
        limit, offset = p[len(present) :]
        page = values[offset : offset + limit]
        return Result([tuple(row[column] for column in columns) for row in page])


# The list helpers need the caller's transaction and the SQL text; the
# connection stashes them for the duration of one execute() call.
_CURRENT_TX: list[_Tx | None] = [None]
_CURRENT_SQL: list[str] = [""]

_SPEC_COLUMNS = (
    "id",
    "family_key",
    "family_name",
    "version_number",
    "name",
    "description",
    "service_role",
    "lifecycle_status",
    "fulfillment_pattern_id",
    "row_version",
    "created_at",
    "updated_at",
    "environment",
    "valid_from",
    "valid_to",
)
_PATTERN_COLUMNS = (
    "id",
    "spec_id",
    "version_number",
    "name",
    "description",
    "lifecycle_status",
    "dsl_version",
    "step_count",
    "content",
    "content_sha256",
    "row_version",
    "created_at",
    "updated_at",
)
_RULE_COLUMNS = (
    "id",
    "product_spec_id",
    "version_number",
    "lifecycle_status",
    "condition_version",
    "condition",
    "row_version",
    "created_at",
    "updated_at",
    "environment",
)
_ARCHETYPE_COLUMNS = (
    "id",
    "code",
    "name",
    "description",
    "status",
    "pattern_id",
    "ponr_milestone",
    "applicable_modifiers",
    "created_by",
    "created_at",
    "updated_at",
)
_MODIFIER_COLUMNS = (
    "id",
    "code",
    "name",
    "description",
    "effect",
    "value_type",
    "minimum",
    "maximum",
    "allowed_values",
    "status",
    "created_by",
    "created_at",
    "updated_at",
)
_VARIANT_COLUMNS = (
    "id",
    "archetype_id",
    "position",
    "pattern_id",
    "ponr_milestone_override",
    "condition",
)
#: Registry collection filters are exactly ``status`` and ``code`` (bound
#: parameters); ``fields=`` never reaches SQL (post-query in the handler).
_REGISTRY_CONDITIONS = {"status": "status = %s", "code": "code = %s"}
_REGISTRY_CONDITION_ORDER = ("status", "code")
_ARCHETYPE_LIST_PREFIX = reg_repo._ARCHETYPE_LIST.split(" ORDER BY")[0].rstrip()
_MODIFIER_LIST_PREFIX = reg_repo._MODIFIER_LIST.split(" ORDER BY")[0].rstrip()


class ConcurrentConnection:
    """One connection: a transaction context and ``execute``."""

    def __init__(self, db: ConcurrentDB) -> None:
        self._db = db
        self._tx: _Tx | None = None

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Result:
        # Save/restore (not clear): a nested transaction (the interleave hook
        # runs the other unit of work to completion) must leave THIS call's
        # stash intact when it finishes.
        prev_tx, prev_sql = _CURRENT_TX[0], _CURRENT_SQL[0]
        _CURRENT_TX[0] = self._tx
        _CURRENT_SQL[0] = sql
        try:
            return self._db.execute(sql, params)
        finally:
            _CURRENT_TX[0] = prev_tx
            _CURRENT_SQL[0] = prev_sql

    @contextmanager
    def transaction(self):
        tx = _Tx(self._db)
        tx.snapshot = copy.deepcopy(self._db.tables)
        self._tx = tx
        try:
            yield self
        except BaseException:
            # Rollback: the buffered writes are discarded with the tx.
            self._tx = None
            raise
        self._tx = None
        self._db._commit(tx)


class ConcurrentProvider:
    """``galaxy_common.db.ConnectionProvider`` over a :class:`ConcurrentDB`."""

    def __init__(self, db: ConcurrentDB) -> None:
        self.db = db

    def connect(self) -> ConcurrentConnection:
        return ConcurrentConnection(self.db)

    def invalidate(self, conn: ConcurrentConnection) -> None:  # pragma: no cover
        pass


# ===========================================================================
# Commit
# ===========================================================================


def _commit(self: ConcurrentDB, tx: _Tx) -> None:
    if self.always_conflict:
        self.conflicts += 1
        raise SerializationError("injected OCC conflict (always_conflict)")
    # 1. Write-write overlap: every written key must still match the snapshot.
    for table, key in tx.writes:
        committed = self.tables[table].get(key)
        snap = tx.snapshot.get(table, {}).get(key)
        if committed != snap:
            self.conflicts += 1
            raise SerializationError(f"write-write conflict on {table}/{key}")
    # 2. Unique constraints on the inserts (a concurrent commit of the same
    #    business key conflicts at commit — the loser retries, design CT-4).
    #    A row deleted by this same transaction (archetype variant replacement:
    #    DELETE by archetype_id then insert positions 0..n-1) no longer blocks
    #    the replacement insert.
    for table, _key, row in tx.inserts:
        row_key = _row_key(table, row)
        for columns in _UNIQUE.get(table, ()):
            for other_key, other in self.tables[table].items():
                if _row_key(table, other) == row_key:
                    continue
                entry = tx.writes.get((table, other_key))
                if entry is not None and entry[0] == "delete":
                    continue
                if all(other.get(c) == row.get(c) for c in columns):
                    self.conflicts += 1
                    raise SerializationError(
                        f"unique violation on commit: {table}{columns}"
                    )
    # 3. Apply the buffered writes in order.
    for (table, key), (op, row) in tx.writes.items():
        if op == "delete":
            self.tables[table].pop(key, None)
        else:
            self.tables[table][key] = row  # type: ignore[assignment]


ConcurrentDB._commit = _commit  # type: ignore[attr-defined]


# ===========================================================================
# Statement handlers (exact-match SQL literals from the repository)
# ===========================================================================


def _row_key(table: str, row: dict[str, Any]) -> str:
    pk = _PK[table]
    if isinstance(pk, tuple):
        return ":".join(str(row[c]) for c in pk)
    return str(row[pk])


def _bump(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["row_version"] = int(row.get("row_version", 0)) + 1
    out["updated_at"] = _now()
    return out


def _insert_check(db: ConcurrentDB, tx: _Tx, table: str, row: dict[str, Any]) -> None:
    """The insert-time unique check sees the transaction's snapshot + own
    writes (DSQL reads never see uncommitted rows of others)."""
    key = _row_key(table, row)
    if (table, key) in tx.writes:
        raise psycopg.errors.UniqueViolation(
            "duplicate key value violates unique constraint"
        )
    for columns in _UNIQUE.get(table, ()):
        for other in tx.visible_table(table).values():
            if other.get("id") == row.get("id"):
                continue
            if all(other.get(c) == row.get(c) for c in columns):
                raise psycopg.errors.UniqueViolation(
                    "duplicate key value violates unique constraint"
                )


def _select_spec(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = tx.visible_row("service_catalog_spec", str(p[0]))
    if row is None:
        return Result()
    return Result([tuple(row[c] for c in _SPEC_COLUMNS)])


def _select_spec_max_version(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    versions = [
        int(row["version_number"])
        for row in tx.visible_table("service_catalog_spec").values()
        if row["family_key"] == p[0] and (row.get("environment") or "dev") == p[1]
    ]
    return Result([(max(versions, default=0),)])


def _insert_spec(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "family_key": p[1],
        "family_name": p[2],
        "version_number": int(p[3]),
        "name": p[4],
        "description": p[5],
        "service_role": p[6],
        "lifecycle_status": "draft",
        "fulfillment_pattern_id": None,
        "row_version": 0,
        "created_at": _now(),
        "updated_at": _now(),
        "environment": p[7],
        "valid_from": p[8],
        "valid_to": p[9],
    }
    _insert_check(db, tx, "service_catalog_spec", row)
    tx.buffer("service_catalog_spec", row["id"], "insert", row)
    return Result(rowcount=1)


def _update_spec_content(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    name, description, spec_id = p[0], p[1], str(p[2])
    row = tx.visible_row("service_catalog_spec", spec_id)
    if row is None:
        return Result(rowcount=0)
    out = _bump(row)
    if name is not None:
        out["name"] = name
    if description is not None:
        out["description"] = description
    tx.buffer("service_catalog_spec", spec_id, "update", out)
    return Result(rowcount=1)


def _update_spec_lifecycle(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    new, spec_id, current = p[0], str(p[1]), p[2]
    row = tx.visible_row("service_catalog_spec", spec_id)
    if row is None or row["lifecycle_status"] != current:
        return Result(rowcount=0)
    out = _bump(row)
    out["lifecycle_status"] = new
    tx.buffer("service_catalog_spec", spec_id, "update", out)
    return Result(rowcount=1)


def _select_valid_from_future(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    """The activation gate (design D6): returns ``valid_from`` when the database
    clock says ``now() < valid_from`` (the gate blocks), else no rows."""
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = tx.visible_row("service_catalog_spec", str(p[0]))
    if row is None:
        return Result()
    valid_from = row.get("valid_from")
    if valid_from is not None and valid_from > _now():
        return Result([(valid_from,)])
    return Result()


def _update_spec_effective_dates(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    valid_from, valid_to, spec_id = p[0], p[1], str(p[2])
    row = tx.visible_row("service_catalog_spec", spec_id)
    if row is None:
        return Result(rowcount=0)
    out = _bump(row)
    out["valid_from"] = valid_from
    out["valid_to"] = valid_to
    tx.buffer("service_catalog_spec", spec_id, "update", out)
    return Result(rowcount=1)


def _select_spec_environment(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    """The read-only pre-read of the stored version's environment (Cedar context)."""
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = tx.visible_row("service_catalog_spec", str(p[0]))
    if row is None:
        return Result()
    return Result([(row.get("environment") or "dev",)])


def _delete_spec(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    spec_id = str(p[0])
    if tx.visible_row("service_catalog_spec", spec_id) is None:
        return Result(rowcount=0)
    tx.buffer("service_catalog_spec", spec_id, "delete", None)
    return Result(rowcount=1)


def _select_chars(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rows = [
        row
        for row in tx.visible_table("service_catalog_characteristic").values()
        if row["spec_id"] == str(p[0])
    ]
    rows.sort(key=lambda row: row["position"])
    columns = (
        "name",
        "value_type",
        "required",
        "min_value",
        "max_value",
        "allowed_values",
    )
    return Result([tuple(row[c] for c in columns) for row in rows])


def _insert_char(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "spec_id": str(p[1]),
        "position": int(p[2]),
        "name": p[3],
        "value_type": p[4],
        "required": bool(p[5]),
        "min_value": p[6],
        "max_value": p[7],
        "allowed_values": p[8],
    }
    tx.buffer("service_catalog_characteristic", row["id"], "insert", row)
    return Result(rowcount=1)


def _delete_chars(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    spec_id = str(p[0])
    count = 0
    for key, row in list(tx.visible_table("service_catalog_characteristic").items()):
        if row["spec_id"] == spec_id:
            tx.buffer("service_catalog_characteristic", key, "delete", None)
            count += 1
    return Result(rowcount=count)


def _bump_spec(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    spec_id = str(p[0])
    row = tx.visible_row("service_catalog_spec", spec_id)
    if row is None:
        return Result(rowcount=0)
    tx.buffer("service_catalog_spec", spec_id, "update", _bump(row))
    return Result(rowcount=1)


def _attach_spec(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    pattern_id, spec_id = str(p[0]), str(p[1])
    row = tx.visible_row("service_catalog_spec", spec_id)
    if row is None or row["lifecycle_status"] != "active":
        return Result(rowcount=0)
    out = _bump(row)
    out["fulfillment_pattern_id"] = pattern_id
    tx.buffer("service_catalog_spec", spec_id, "update", out)
    return Result(rowcount=1)


def _detach_spec(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    spec_id = str(p[0])
    row = tx.visible_row("service_catalog_spec", spec_id)
    if row is None or row["lifecycle_status"] != "active":
        return Result(rowcount=0)
    out = _bump(row)
    out["fulfillment_pattern_id"] = None
    tx.buffer("service_catalog_spec", spec_id, "update", out)
    return Result(rowcount=1)


def _guard_target_specs(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    targets = [str(t) for t in p[0]]
    count = 0
    for spec_id in targets:
        row = tx.visible_row("service_catalog_spec", spec_id)
        if row is not None and row["lifecycle_status"] == "active":
            tx.buffer("service_catalog_spec", spec_id, "update", _bump(row))
            count += 1
    return Result(rowcount=count)


def _select_pattern(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = tx.visible_row("service_catalog_pattern", str(p[0]))
    if row is None:
        return Result()
    return Result([tuple(row[c] for c in _PATTERN_COLUMNS)])


def _select_pattern_max_version(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    versions = [
        int(row["version_number"])
        for row in tx.visible_table("service_catalog_pattern").values()
        if row["spec_id"] == str(p[0])
    ]
    return Result([(max(versions, default=0),)])


def _insert_pattern(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "spec_id": str(p[1]),
        "version_number": int(p[2]),
        "name": p[3],
        "description": p[4],
        "lifecycle_status": "draft",
        "dsl_version": p[5],
        "step_count": int(p[6]),
        "content": p[7],
        "content_sha256": p[8],
        "row_version": 0,
        "created_at": _now(),
        "updated_at": _now(),
    }
    _insert_check(db, tx, "service_catalog_pattern", row)
    tx.buffer("service_catalog_pattern", row["id"], "insert", row)
    return Result(rowcount=1)


def _update_pattern_content(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    name, description, dsl_version, step_count, content, sha, pattern_id = p
    row = tx.visible_row("service_catalog_pattern", str(pattern_id))
    if row is None:
        return Result(rowcount=0)
    out = _bump(row)
    if name is not None:
        out["name"] = name
    if description is not None:
        out["description"] = description
    if content is not None:
        out["dsl_version"] = dsl_version
        out["step_count"] = step_count
        out["content"] = content
        out["content_sha256"] = sha
    tx.buffer("service_catalog_pattern", str(pattern_id), "update", out)
    return Result(rowcount=1)


def _update_pattern_meta(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    name, description, pattern_id = p[0], p[1], str(p[2])
    row = tx.visible_row("service_catalog_pattern", pattern_id)
    if row is None:
        return Result(rowcount=0)
    out = _bump(row)
    if name is not None:
        out["name"] = name
    if description is not None:
        out["description"] = description
    tx.buffer("service_catalog_pattern", pattern_id, "update", out)
    return Result(rowcount=1)


def _update_pattern_lifecycle(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    new, pattern_id, current = p[0], str(p[1]), p[2]
    row = tx.visible_row("service_catalog_pattern", pattern_id)
    if row is None or row["lifecycle_status"] != current:
        return Result(rowcount=0)
    out = _bump(row)
    out["lifecycle_status"] = new
    tx.buffer("service_catalog_pattern", pattern_id, "update", out)
    return Result(rowcount=1)


def _bump_pattern(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    pattern_id = str(p[0])
    row = tx.visible_row("service_catalog_pattern", pattern_id)
    if row is None:
        return Result(rowcount=0)
    tx.buffer("service_catalog_pattern", pattern_id, "update", _bump(row))
    return Result(rowcount=1)


def _delete_pattern(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    pattern_id = str(p[0])
    if tx.visible_row("service_catalog_pattern", pattern_id) is None:
        return Result(rowcount=0)
    tx.buffer("service_catalog_pattern", pattern_id, "delete", None)
    return Result(rowcount=1)


def _first_pattern_of_spec(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rows = [
        row
        for row in tx.visible_table("service_catalog_pattern").values()
        if row["spec_id"] == str(p[0])
    ]
    rows.sort(key=lambda row: (row["created_at"], row["id"]))
    if not rows:
        return Result()
    row = rows[0]
    return Result([(row["id"], row["lifecycle_status"])])


def _first_spec_pointing_at(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rows = [
        row
        for row in tx.visible_table("service_catalog_spec").values()
        if row["fulfillment_pattern_id"] == str(p[0])
    ]
    rows.sort(key=lambda row: (row["created_at"], row["id"]))
    if not rows:
        return Result()
    return Result([(rows[0]["id"],)])


def _upsert_dry_run(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row_id, pattern_id, sha, created_by = str(p[0]), str(p[1]), p[2], p[3]
    existing = next(
        (
            (key, row)
            for key, row in tx.visible_table("service_catalog_dry_run").items()
            if row["pattern_id"] == pattern_id and row["content_sha256"] == sha
        ),
        None,
    )
    if existing is not None:
        key, row = existing
        out = dict(row)
        out["created_by"] = created_by
        out["created_at"] = _now()
        tx.buffer("service_catalog_dry_run", key, "update", out)
    else:
        row = {
            "id": row_id,
            "pattern_id": pattern_id,
            "content_sha256": sha,
            "created_by": created_by,
            "created_at": _now(),
        }
        tx.buffer("service_catalog_dry_run", row_id, "insert", row)
    return Result(rowcount=1)


def _prune_dry_runs(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    pattern_id, _pattern_id, retention = str(p[0]), str(p[1]), int(p[2])
    rows = [
        (key, row)
        for key, row in tx.visible_table("service_catalog_dry_run").items()
        if row["pattern_id"] == pattern_id
    ]
    rows.sort(key=lambda item: (item[1]["created_at"], item[1]["id"]), reverse=True)
    count = 0
    for key, row in rows[retention:]:
        tx.buffer("service_catalog_dry_run", key, "delete", None)
        count += 1
    return Result(rowcount=count)


def _select_dry_run(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    for row in tx.visible_table("service_catalog_dry_run").values():
        if row["pattern_id"] == str(p[0]) and row["content_sha256"] == p[1]:
            return Result([(row["id"],)])
    return Result()


def _delete_dry_runs(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    pattern_id = str(p[0])
    count = 0
    for key, row in list(tx.visible_table("service_catalog_dry_run").items()):
        if row["pattern_id"] == pattern_id:
            tx.buffer("service_catalog_dry_run", key, "delete", None)
            count += 1
    return Result(rowcount=count)


def _select_rule(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = tx.visible_row("service_catalog_rule", str(p[0]))
    if row is None:
        return Result()
    return Result([tuple(row[c] for c in _RULE_COLUMNS)])


def _select_rule_max_version(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    versions = [
        int(row["version_number"])
        for row in tx.visible_table("service_catalog_rule").values()
        if row["product_spec_id"] == str(p[0])
        and (row.get("environment") or "dev") == str(p[1])
    ]
    return Result([(max(versions, default=0),)])


def _insert_rule(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "product_spec_id": str(p[1]),
        "version_number": int(p[2]),
        "lifecycle_status": "draft",
        "condition_version": p[3],
        "condition": p[4],
        "row_version": 0,
        "created_at": _now(),
        "updated_at": _now(),
        "environment": str(p[5]),
    }
    _insert_check(db, tx, "service_catalog_rule", row)
    tx.buffer("service_catalog_rule", row["id"], "insert", row)
    return Result(rowcount=1)


def _update_rule_content(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    condition, rule_id = p[0], str(p[1])
    row = tx.visible_row("service_catalog_rule", rule_id)
    if row is None or row["lifecycle_status"] != "draft":
        return Result(rowcount=0)
    out = _bump(row)
    out["condition"] = condition
    tx.buffer("service_catalog_rule", rule_id, "update", out)
    return Result(rowcount=1)


def _touch_rule(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rule_id = str(p[0])
    row = tx.visible_row("service_catalog_rule", rule_id)
    if row is None or row["lifecycle_status"] != "draft":
        return Result(rowcount=0)
    tx.buffer("service_catalog_rule", rule_id, "update", _bump(row))
    return Result(rowcount=1)


def _set_rule_state(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    new, rule_id, current = p[0], str(p[1]), p[2]
    row = tx.visible_row("service_catalog_rule", rule_id)
    if row is None or row["lifecycle_status"] != current:
        return Result(rowcount=0)
    out = _bump(row)
    out["lifecycle_status"] = new
    tx.buffer("service_catalog_rule", rule_id, "update", out)
    return Result(rowcount=1)


def _delete_rule(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rule_id = str(p[0])
    if tx.visible_row("service_catalog_rule", rule_id) is None:
        return Result(rowcount=0)
    tx.buffer("service_catalog_rule", rule_id, "delete", None)
    return Result(rowcount=1)


def _select_targets(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rows = [
        row
        for row in tx.visible_table("service_catalog_rule_target").values()
        if row["rule_id"] == str(p[0])
    ]
    rows.sort(key=lambda row: row["position"])
    columns = (
        "spec_id",
        "service_role",
        "multiplicity",
        "mappings",
        "product_link_check",
    )
    return Result([tuple(row[c] for c in columns) for row in rows])


def _insert_target(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "rule_id": str(p[1]),
        "position": int(p[2]),
        "spec_id": str(p[3]),
        "service_role": p[4],
        "multiplicity": p[5],
        "mappings": p[6],
        "product_link_check": p[7],
    }
    tx.buffer("service_catalog_rule_target", row["id"], "insert", row)
    return Result(rowcount=1)


def _delete_targets(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rule_id = str(p[0])
    count = 0
    for key, row in list(tx.visible_table("service_catalog_rule_target").items()):
        if row["rule_id"] == rule_id:
            tx.buffer("service_catalog_rule_target", key, "delete", None)
            count += 1
    return Result(rowcount=count)


def _upsert_head(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    """G1: upsert the rule head (write the key) and RETURN active_rule_id.

    The head is keyed ``(product_spec_id, environment)`` (ADR-0026 §6)."""
    tx = _CURRENT_TX[0]
    assert tx is not None
    product_spec_id = str(p[0])
    environment = str(p[1])
    key = f"{product_spec_id}:{environment}"
    row = tx.visible_row("service_catalog_rule_head", key)
    if row is None:
        row = {
            "product_spec_id": product_spec_id,
            "environment": environment,
            "active_rule_id": None,
            "row_version": 0,
            "updated_at": _now(),
        }
        tx.buffer("service_catalog_rule_head", key, "insert", row)
    else:
        tx.buffer("service_catalog_rule_head", key, "update", _bump(row))
    return Result([(row["active_rule_id"],)])


def _set_head(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    active_rule_id, product_spec_id, environment = p[0], str(p[1]), str(p[2])
    key = f"{product_spec_id}:{environment}"
    row = tx.visible_row("service_catalog_rule_head", key)
    if row is None:
        return Result(rowcount=0)
    out = dict(row)
    out["active_rule_id"] = active_rule_id
    out["updated_at"] = _now()
    tx.buffer("service_catalog_rule_head", key, "update", out)
    return Result(rowcount=1)


def _active_rule_for(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rows = [
        row
        for row in tx.visible_table("service_catalog_rule").values()
        if row["product_spec_id"] == str(p[0]) and row["lifecycle_status"] == "active"
    ]
    # The decomposition-head resolution: the highest-environment active rule
    # (prod > test > dev), highest version as the tiebreak.
    rank = {"prod": 3, "test": 2}
    rows.sort(
        key=lambda row: (
            rank.get(row.get("environment") or "dev", 1),
            row["version_number"],
        ),
        reverse=True,
    )
    if not rows:
        return Result()
    return Result([(rows[0]["id"],)])


def _rule_referrer(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    spec_id, states = str(p[0]), [str(s) for s in p[1]]
    targets = [
        target
        for target in tx.visible_table("service_catalog_rule_target").values()
        if target["spec_id"] == spec_id
    ]
    candidates = []
    for target in targets:
        rule = tx.visible_row("service_catalog_rule", target["rule_id"])
        if rule is not None and rule["lifecycle_status"] in states:
            candidates.append(rule)
    candidates.sort(key=lambda rule: (rule["created_at"], rule["id"]))
    if not candidates:
        return Result()
    rule = candidates[0]
    return Result(
        [
            (
                rule["id"],
                rule["lifecycle_status"],
                rule["product_spec_id"],
                rule["version_number"],
            )
        ]
    )


def _insert_outbox(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "aggregate_id": p[1],
        "event_type": p[2],
        "payload": p[3],
    }
    tx.buffer("service_catalog_outbox", row["id"], "insert", row)
    return Result(rowcount=1)


def _insert_audit(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    """The shared AuditWriter's catalog-shape INSERT (no ``id`` param — the DDL
    ``DEFAULT gen_random_uuid()`` supplies it). Stored so audit rows are
    inspectable; the audit table has no business unique key."""
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(uuid.uuid4()),
        "entity_type": p[0],
        "entity_id": p[1],
        "environment": p[2],
        "action": p[3],
        "actor_id": p[4],
        "actor_type": p[5],
        "correlation_id": p[6],
        "old_values": p[7],
        "new_values": p[8],
        "context": p[9],
    }
    tx.buffer("service_catalog_audit_record", row["id"], "insert", row)
    return Result(rowcount=1)


# ===========================================================================
# Registry vocabulary (archetype / modifier definitions + shared guard row)
# ===========================================================================


def _decode_json(value: Any) -> Any:
    """jsonb columns are stored decoded (Python objects) and parsed on write."""
    if isinstance(value, str):
        return json.loads(value)
    return value


def _upsert_registry_guard(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    """The shared write-skew serializer row (migration 0066, guard F-1).

    First write inserts ``(guard_key, 1)``; subsequent writes increment
    ``row_version``. A concurrent transaction commits over a snapshot without
    this row (or an older version), so its commit collides (``40001``) and the
    whole transaction body retries against the winner's committed rows.
    """
    tx = _CURRENT_TX[0]
    assert tx is not None
    key = str(p[0])
    row = tx.visible_row("service_catalog_registry_guard", key)
    if row is None:
        tx.buffer(
            "service_catalog_registry_guard",
            key,
            "insert",
            {"guard_key": key, "row_version": 1, "updated_at": _now()},
        )
    else:
        out = dict(row)
        out["row_version"] = int(row.get("row_version", 0)) + 1
        out["updated_at"] = _now()
        tx.buffer("service_catalog_registry_guard", key, "update", out)
    return Result(rowcount=1)


def _select_archetype_by_id(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = tx.visible_row("service_catalog_archetype", str(p[0]))
    if row is None:
        return Result()
    return Result([tuple(row[c] for c in _ARCHETYPE_COLUMNS)])


def _select_archetype_by_code(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    code = str(p[0])
    rows = [
        row
        for row in tx.visible_table("service_catalog_archetype").values()
        if str(row.get("code")) == code
    ]
    rows.sort(key=lambda row: (row.get("created_at"), str(row.get("id"))))
    if not rows:
        return Result()
    row = rows[0]
    return Result([tuple(row[c] for c in _ARCHETYPE_COLUMNS)])


def _select_variants(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    archetype_id = str(p[0])
    rows = [
        row
        for row in tx.visible_table("service_catalog_archetype_variant").values()
        if str(row.get("archetype_id")) == archetype_id
    ]
    rows.sort(key=lambda row: int(row.get("position", 0)))
    return Result([tuple(row[c] for c in _VARIANT_COLUMNS) for row in rows])


def _insert_archetype(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "code": p[1],
        "name": p[2],
        "description": p[3],
        "status": "active",
        "pattern_id": str(p[4]),
        "ponr_milestone": p[5],
        "applicable_modifiers": _decode_json(p[6]) or [],
        "created_by": p[7],
        "created_at": _now(),
        "updated_at": _now(),
    }
    _insert_check(db, tx, "service_catalog_archetype", row)
    tx.buffer("service_catalog_archetype", row["id"], "insert", row)
    return Result(rowcount=1)


def _insert_variant(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "archetype_id": str(p[1]),
        "position": int(p[2]),
        "pattern_id": str(p[3]),
        "ponr_milestone_override": p[4],
        "condition": _decode_json(p[5]) or [],
    }
    _insert_check(db, tx, "service_catalog_archetype_variant", row)
    tx.buffer("service_catalog_archetype_variant", row["id"], "insert", row)
    return Result(rowcount=1)


def _update_archetype_content(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    name, description, pattern_id, milestone, modifiers_json, archetype_id = p
    row = tx.visible_row("service_catalog_archetype", str(archetype_id))
    if row is None:
        return Result(rowcount=0)
    out = dict(row)
    out["name"] = name
    out["description"] = description
    out["pattern_id"] = str(pattern_id)
    out["ponr_milestone"] = milestone
    out["applicable_modifiers"] = _decode_json(modifiers_json) or []
    out["updated_at"] = _now()
    tx.buffer("service_catalog_archetype", str(archetype_id), "update", out)
    return Result(rowcount=1)


def _retire_archetype(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    archetype_id = str(p[0])
    row = tx.visible_row("service_catalog_archetype", archetype_id)
    if row is None or row.get("status") != "active":
        return Result(rowcount=0)
    out = dict(row)
    out["status"] = "retired"
    out["updated_at"] = _now()
    tx.buffer("service_catalog_archetype", archetype_id, "update", out)
    return Result(rowcount=1)


def _delete_archetype_variants(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    archetype_id = str(p[0])
    count = 0
    for key, row in list(tx.visible_table("service_catalog_archetype_variant").items()):
        if str(row.get("archetype_id")) == archetype_id:
            tx.buffer("service_catalog_archetype_variant", key, "delete", None)
            count += 1
    return Result(rowcount=count)


def _select_modifier_by_id(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = tx.visible_row("service_catalog_modifier", str(p[0]))
    if row is None:
        return Result()
    return Result([tuple(row[c] for c in _MODIFIER_COLUMNS)])


def _select_modifier_by_code(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    code = str(p[0])
    rows = [
        row
        for row in tx.visible_table("service_catalog_modifier").values()
        if str(row.get("code")) == code
    ]
    rows.sort(key=lambda row: (row.get("created_at"), str(row.get("id"))))
    if not rows:
        return Result()
    row = rows[0]
    return Result([tuple(row[c] for c in _MODIFIER_COLUMNS)])


def _insert_modifier(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row = {
        "id": str(p[0]),
        "code": p[1],
        "name": p[2],
        "description": p[3],
        "effect": p[4],
        "value_type": p[5],
        "minimum": p[6],
        "maximum": p[7],
        "allowed_values": _decode_json(p[8]) or [],
        "status": "active",
        "created_by": p[9],
        "created_at": _now(),
        "updated_at": _now(),
    }
    _insert_check(db, tx, "service_catalog_modifier", row)
    tx.buffer("service_catalog_modifier", row["id"], "insert", row)
    return Result(rowcount=1)


def _update_modifier_content(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    name, description, effect, minimum, maximum, allowed_json, modifier_id = p
    row = tx.visible_row("service_catalog_modifier", str(modifier_id))
    if row is None:
        return Result(rowcount=0)
    out = dict(row)
    out["name"] = name
    out["description"] = description
    out["effect"] = effect
    out["minimum"] = minimum
    out["maximum"] = maximum
    out["allowed_values"] = _decode_json(allowed_json) or []
    out["updated_at"] = _now()
    tx.buffer("service_catalog_modifier", str(modifier_id), "update", out)
    return Result(rowcount=1)


def _retire_modifier(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    modifier_id = str(p[0])
    row = tx.visible_row("service_catalog_modifier", modifier_id)
    if row is None or row.get("status") != "active":
        return Result(rowcount=0)
    out = dict(row)
    out["status"] = "retired"
    out["updated_at"] = _now()
    tx.buffer("service_catalog_modifier", modifier_id, "update", out)
    return Result(rowcount=1)


def _select_archetype_referrer_base(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    pattern_id = str(p[0])
    rows = [
        row
        for row in tx.visible_table("service_catalog_archetype").values()
        if str(row.get("pattern_id")) == pattern_id
    ]
    rows.sort(key=lambda row: (row.get("created_at"), str(row.get("id"))))
    if not rows:
        return Result()
    first = rows[0]
    return Result([(first["id"], first["code"], first["status"])])


def _select_archetype_referrer_variant(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    pattern_id = str(p[0])
    archetypes = tx.visible_table("service_catalog_archetype")
    matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for variant in tx.visible_table("service_catalog_archetype_variant").values():
        if str(variant.get("pattern_id")) != pattern_id:
            continue
        archetype = archetypes.get(str(variant.get("archetype_id")))
        if archetype is not None:
            matched.append((archetype, variant))
    matched.sort(
        key=lambda pair: (
            pair[0].get("created_at"),
            str(pair[0].get("id")),
            int(pair[1].get("position", 0)),
        )
    )
    if not matched:
        return Result()
    archetype, _variant = matched[0]
    return Result([(archetype["id"], archetype["code"], archetype["status"])])


def _select_active_archetype_base_refs(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rows = [
        row
        for row in tx.visible_table("service_catalog_archetype").values()
        if row.get("status") == "active"
    ]
    rows.sort(key=lambda row: (row.get("created_at"), str(row.get("id"))))
    return Result([(row["id"], row["code"], row["pattern_id"]) for row in rows])


def _select_active_archetype_variant_refs(
    db: ConcurrentDB, p: tuple[Any, ...]
) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    archetypes = tx.visible_table("service_catalog_archetype")
    linked: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for variant in tx.visible_table("service_catalog_archetype_variant").values():
        archetype = archetypes.get(str(variant.get("archetype_id")))
        if archetype is not None and archetype.get("status") == "active":
            linked.append((archetype, variant))
    linked.sort(
        key=lambda pair: (
            pair[0].get("created_at"),
            str(pair[0].get("id")),
            int(pair[1].get("position", 0)),
        )
    )
    return Result(
        [
            (archetype["id"], archetype["code"], variant["pattern_id"])
            for archetype, variant in linked
        ]
    )


def _select_active_archetype_modifiers(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    rows = [
        row
        for row in tx.visible_table("service_catalog_archetype").values()
        if row.get("status") == "active"
    ]
    rows.sort(key=lambda row: (row.get("created_at"), str(row.get("id"))))
    return Result(
        [
            (row["id"], row["code"], row.get("applicable_modifiers") or [])
            for row in rows
        ]
    )


def _select_active_archetype_conditions(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    archetypes = tx.visible_table("service_catalog_archetype")
    linked: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for variant in tx.visible_table("service_catalog_archetype_variant").values():
        archetype = archetypes.get(str(variant.get("archetype_id")))
        if archetype is not None and archetype.get("status") == "active":
            linked.append((archetype, variant))
    linked.sort(
        key=lambda pair: (
            pair[0].get("created_at"),
            str(pair[0].get("id")),
            int(pair[1].get("position", 0)),
        )
    )
    return Result(
        [
            (archetype["id"], archetype["code"], variant.get("condition") or [])
            for archetype, variant in linked
        ]
    )


def _mark_outbox_published(db: ConcurrentDB, p: tuple[Any, ...]) -> Result:
    tx = _CURRENT_TX[0]
    assert tx is not None
    row_id = str(p[0])
    row = tx.visible_row("service_catalog_outbox", row_id)
    if row is None or row.get("published_at") is not None:
        return Result(rowcount=0)
    out = dict(row)
    out["published_at"] = _now()
    tx.buffer("service_catalog_outbox", row_id, "update", out)
    return Result(rowcount=1)


_EXACT: dict[str, Callable[[ConcurrentDB, tuple[Any, ...]], Result]] = {
    repo._SELECT_SPEC: _select_spec,
    repo._SELECT_SPEC_MAX_VERSION: _select_spec_max_version,
    repo._INSERT_SPEC: _insert_spec,
    repo._UPDATE_SPEC_CONTENT: _update_spec_content,
    repo._UPDATE_SPEC_LIFECYCLE: _update_spec_lifecycle,
    repo._SELECT_VALID_FROM_FUTURE: _select_valid_from_future,
    repo._UPDATE_SPEC_EFFECTIVE_DATES: _update_spec_effective_dates,
    repo._SELECT_SPEC_ENVIRONMENT: _select_spec_environment,
    repo._DELETE_SPEC: _delete_spec,
    repo._SELECT_CHARS: _select_chars,
    repo._INSERT_CHAR: _insert_char,
    repo._DELETE_CHARS: _delete_chars,
    repo._BUMP_SPEC: _bump_spec,
    repo._ATTACH_SPEC: _attach_spec,
    repo._DETACH_SPEC: _detach_spec,
    repo._GUARD_TARGET_SPECS: _guard_target_specs,
    repo._SELECT_PATTERN: _select_pattern,
    repo._SELECT_PATTERN_MAX_VERSION: _select_pattern_max_version,
    repo._INSERT_PATTERN: _insert_pattern,
    repo._UPDATE_PATTERN_CONTENT: _update_pattern_content,
    repo._UPDATE_PATTERN_META: _update_pattern_meta,
    repo._UPDATE_PATTERN_LIFECYCLE: _update_pattern_lifecycle,
    repo._BUMP_PATTERN: _bump_pattern,
    repo._DELETE_PATTERN: _delete_pattern,
    repo._FIRST_PATTERN_OF_SPEC: _first_pattern_of_spec,
    repo._FIRST_SPEC_POINTING_AT: _first_spec_pointing_at,
    repo._UPSERT_DRY_RUN: _upsert_dry_run,
    repo._PRUNE_DRY_RUNS: _prune_dry_runs,
    repo._SELECT_DRY_RUN: _select_dry_run,
    repo._DELETE_DRY_RUNS: _delete_dry_runs,
    repo._SELECT_RULE: _select_rule,
    repo._SELECT_RULE_MAX_VERSION: _select_rule_max_version,
    repo._INSERT_RULE: _insert_rule,
    repo._UPDATE_RULE_CONTENT: _update_rule_content,
    repo._TOUCH_RULE: _touch_rule,
    repo._SET_RULE_STATE: _set_rule_state,
    repo._DELETE_RULE: _delete_rule,
    repo._SELECT_TARGETS: _select_targets,
    repo._INSERT_TARGET: _insert_target,
    repo._DELETE_TARGETS: _delete_targets,
    repo._UPSERT_HEAD: _upsert_head,
    repo._SET_HEAD: _set_head,
    repo._ACTIVE_RULE_FOR: _active_rule_for,
    repo._RULE_REFERRER: _rule_referrer,
    # The mark-published SQL is owned by the shared outbox tail.
    update_from(
        "service_catalog_outbox",
        set_fragments=("published_at = now()",),
        where=("id = %s", "published_at IS NULL"),
    ): _mark_outbox_published,
    # -- registry vocabulary (archetype / modifier / shared guard row) ------
    reg_repo._UPSERT_REGISTRY_GUARD: _upsert_registry_guard,
    reg_repo._SELECT_ARCHETYPE_BY_ID: _select_archetype_by_id,
    reg_repo._SELECT_ARCHETYPE_BY_CODE: _select_archetype_by_code,
    reg_repo._SELECT_VARIANTS: _select_variants,
    reg_repo._INSERT_ARCHETYPE: _insert_archetype,
    reg_repo._INSERT_VARIANT: _insert_variant,
    reg_repo._UPDATE_ARCHETYPE_CONTENT: _update_archetype_content,
    reg_repo._RETIRE_ARCHETYPE: _retire_archetype,
    reg_repo._DELETE_ARCHETYPE_VARIANTS: _delete_archetype_variants,
    reg_repo._SELECT_MODIFIER_BY_ID: _select_modifier_by_id,
    reg_repo._SELECT_MODIFIER_BY_CODE: _select_modifier_by_code,
    reg_repo._INSERT_MODIFIER: _insert_modifier,
    reg_repo._UPDATE_MODIFIER_CONTENT: _update_modifier_content,
    reg_repo._RETIRE_MODIFIER: _retire_modifier,
    reg_repo._SELECT_ARCHETYPE_REFERRER_BASE: _select_archetype_referrer_base,
    reg_repo._SELECT_ARCHETYPE_REFERRER_VARIANT: _select_archetype_referrer_variant,
    reg_repo._SELECT_ACTIVE_ARCHETYPE_BASE_REFS: _select_active_archetype_base_refs,
    reg_repo._SELECT_ACTIVE_ARCHETYPE_VARIANT_REFS: _select_active_archetype_variant_refs,
    reg_repo._SELECT_ACTIVE_ARCHETYPE_MODIFIERS: _select_active_archetype_modifiers,
    reg_repo._SELECT_ACTIVE_ARCHETYPE_CONDITIONS: _select_active_archetype_conditions,
}
