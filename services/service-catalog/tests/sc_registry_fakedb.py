"""In-memory DSQL fake for the service-catalog registry tests (test-only).

Understands exactly the fixed SQL vocabulary :mod:`service_catalog.registry_repository`
issues (``SELECT`` by id / by code / ``COUNT`` / page, archetype + variant insert,
guarded retirement, content updates, variant replacement, the fallback variant
delete, the guard-row upsert, the local guard/referrer queries, the outbox insert
and the conditional publish marking), plus the audit-row insert the registry
handlers use, so handler tests run with real read-your-write semantics and no
AWS. Object graphs mirror ``sc_reference_data_fakedb.ReferenceDSQL``: rows are
dicts, jsonb columns (``applicable_modifiers``, ``condition``,
``allowed_values``, outbox ``payload``, audit value maps) are stored parsed and
returned as Python objects, and rows are projected to positional tuples in the
SELECT's column order (the module maps rows positionally, as psycopg does).

``UNIQUE (code)`` on ``service_catalog_archetype`` / ``service_catalog_modifier``
(and the variant ``(archetype_id, position)`` pair) raises a real
``psycopg.errors.UniqueViolation`` (SQLSTATE ``23505``). A transaction snapshots
the state at ``__enter__`` and restores it when the body raises, so a failed
attempt's guard-row increment, insert, audit, outbox or variant replacement is
discarded — the atomicity the registry handlers rely on.

This is a test helper, not shipped surface.
"""

from __future__ import annotations

import itertools
import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any

import psycopg

__all__ = ["RegistryDSQL", "RegistryProvider"]

#: The jsonb columns this schema decodes in memory (never filtered in SQL).
_JSONB_COLUMNS = frozenset(
    {
        "applicable_modifiers",  # service_catalog_archetype
        "condition",  # service_catalog_archetype_variant
        "allowed_values",  # service_catalog_modifier
        "old_values",  # service_catalog_audit_record
        "new_values",
        "context",
        "payload",  # service_catalog_outbox
    }
)

#: DDL UNIQUE constraints enforced on insert (SQLSTATE 23505).
_UNIQUE_CONSTRAINTS: dict[str, tuple[tuple[tuple[str, ...], str], ...]] = {
    "service_catalog_archetype": ((("code",), "uq_sc_archetype_code"),),
    "service_catalog_modifier": ((("code",), "uq_sc_modifier_code"),),
    "service_catalog_archetype_variant": (
        (("archetype_id", "position"), "uq_sc_archetype_variant_position"),
    ),
}

_UPSERT_GUARD_RE = re.compile(
    r"INSERT\s+INTO\s+service_catalog_registry_guard\s*\(\s*guard_key,\s*row_version\s*\)\s*"
    r"VALUES\s*\(\s*%s\s*,\s*1\s*\)\s*ON\s+CONFLICT\s*\(\s*guard_key\s*\)\s+DO\s+UPDATE\s+SET\s+"
    r"row_version\s*=\s*service_catalog_registry_guard\.row_version\s*\+\s*1,\s*"
    r"updated_at\s*=\s*now\(\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_REFERRER_BASE_RE = re.compile(
    r"SELECT\s+id,\s*code,\s*status\s+FROM\s+service_catalog_archetype\s+"
    r"WHERE\s+pattern_id\s*=\s*%s\s+ORDER\s+BY\s+created_at,\s*id\s+LIMIT\s+1\s*$",
    re.IGNORECASE | re.DOTALL,
)
_REFERRER_VARIANT_RE = re.compile(
    r"SELECT\s+a\.id,\s*a\.code,\s*a\.status\s+FROM\s+service_catalog_archetype_variant\s+v\s+"
    r"JOIN\s+service_catalog_archetype\s+a\s+ON\s+a\.id\s*=\s*v\.archetype_id\s+"
    r"WHERE\s+v\.pattern_id\s*=\s*%s\s+"
    r"ORDER\s+BY\s+a\.created_at,\s*a\.id,\s*v\.position\s+LIMIT\s+1\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ACTIVE_VARIANT_REFS_RE = re.compile(
    r"SELECT\s+a\.id,\s*a\.code,\s*v\.pattern_id\s+FROM\s+service_catalog_archetype_variant\s+v\s+"
    r"JOIN\s+service_catalog_archetype\s+a\s+ON\s+a\.id\s*=\s*v\.archetype_id\s+"
    r"WHERE\s+a\.status\s*=\s*'active'\s+"
    r"ORDER\s+BY\s+a\.created_at,\s*a\.id,\s*v\.position\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ACTIVE_CONDITIONS_RE = re.compile(
    r"SELECT\s+a\.id,\s*a\.code,\s*v\.condition\s+FROM\s+service_catalog_archetype_variant\s+v\s+"
    r"JOIN\s+service_catalog_archetype\s+a\s+ON\s+a\.id\s*=\s*v\.archetype_id\s+"
    r"WHERE\s+a\.status\s*=\s*'active'\s+"
    r"ORDER\s+BY\s+a\.created_at,\s*a\.id,\s*v\.position\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+"
    r"(?P<table>service_catalog_archetype|service_catalog_modifier)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+"
    r"(?P<table>service_catalog_archetype|service_catalog_modifier)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+ORDER\s+BY\s+created_at,\s*id)?"
    r"(?:\s+LIMIT\s+(?P<limit>%s|\d+)(?:\s+OFFSET\s+(?P<offset>%s))?)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_VARIANTS_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+service_catalog_archetype_variant\s+"
    r"WHERE\s+archetype_id\s*=\s*%s\s+ORDER\s+BY\s+position\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_REGISTRY_RE = re.compile(
    r"INSERT\s+INTO\s+(?P<table>service_catalog_archetype|service_catalog_archetype_variant"
    r"|service_catalog_modifier)\s*\((?P<cols>[^)]*)\)\s*VALUES\s*\((?P<ph>[^)]*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_ARCHETYPE_RE = re.compile(
    r"UPDATE\s+service_catalog_archetype\s+SET\s+name\s*=\s*%s,\s*description\s*=\s*%s,\s*"
    r"pattern_id\s*=\s*%s,\s*ponr_milestone\s*=\s*%s,\s*applicable_modifiers\s*=\s*%s::jsonb,\s*"
    r"updated_at\s*=\s*now\(\)\s+WHERE\s+id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_RETIRE_ARCHETYPE_RE = re.compile(
    r"UPDATE\s+service_catalog_archetype\s+SET\s+status\s*=\s*'retired',\s*"
    r"updated_at\s*=\s*now\(\)\s+WHERE\s+id\s*=\s*%s\s+AND\s+status\s*=\s*'active'\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DELETE_VARIANTS_RE = re.compile(
    r"DELETE\s+FROM\s+service_catalog_archetype_variant\s+WHERE\s+archetype_id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_MODIFIER_RE = re.compile(
    r"UPDATE\s+service_catalog_modifier\s+SET\s+name\s*=\s*%s,\s*description\s*=\s*%s,\s*"
    r"effect\s*=\s*%s,\s*minimum\s*=\s*%s,\s*maximum\s*=\s*%s,\s*"
    r"allowed_values\s*=\s*%s::jsonb,\s*updated_at\s*=\s*now\(\)\s+WHERE\s+id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_RETIRE_MODIFIER_RE = re.compile(
    r"UPDATE\s+service_catalog_modifier\s+SET\s+status\s*=\s*'retired',\s*"
    r"updated_at\s*=\s*now\(\)\s+WHERE\s+id\s*=\s*%s\s+AND\s+status\s*=\s*'active'\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_OUTBOX_RE = re.compile(
    r"INSERT\s+INTO\s+service_catalog_outbox\s*\((?P<cols>[^)]*)\)\s*"
    r"VALUES\s*\((?P<ph>[^)]*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MARK_PUBLISHED_RE = re.compile(
    r"UPDATE\s+service_catalog_outbox\s+SET\s+published_at\s*=\s*now\(\)\s+"
    r"WHERE\s+id\s*=\s*%s\s+AND\s+published_at\s+IS\s+NULL\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_AUDIT_RE = re.compile(
    r"INSERT\s+INTO\s+service_catalog_audit_record\s*\((?P<cols>[^)]*)\)\s*"
    r"VALUES\s*\((?P<ph>[^)]*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_WHERE_COND_RE = re.compile(r"(?P<col>\w+)\s*=\s*(?P<rhs>%s|'[^']*')", re.IGNORECASE)


class _Result:
    """psycopg-cursor stand-in: ``fetchall()`` and ``rowcount`` are used."""

    def __init__(
        self,
        rows: Sequence[Sequence[Any]] = (),
        rowcount: int = 0,
    ) -> None:
        self._rows = [tuple(row) for row in rows]
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


def _split_cols(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _split_exprs(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _order_key(row: dict[str, Any]) -> tuple[str, str]:
    return (str(row.get("created_at")), str(row.get("id")))


class RegistryDSQL:
    """Stateful in-memory DSQL connection for the registry vocabulary."""

    def __init__(self) -> None:
        self.archetypes: list[dict[str, Any]] = []
        self.variants: list[dict[str, Any]] = []
        self.modifiers: list[dict[str, Any]] = []
        self.outbox: list[dict[str, Any]] = []
        self.audit_records: list[dict[str, Any]] = []
        self.identity_audit: list[tuple[Any, ...]] = []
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
        self.guard: dict[str, int] = {}
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self._clock = itertools.count()

    def _ts(self) -> str:
        return (
            datetime(2026, 12, 16, tzinfo=UTC) + timedelta(seconds=next(self._clock))
        ).isoformat()

    # -- transaction context manager -------------------------------------
    def transaction(self) -> _Txn:
        return _Txn(self)

    # -- execute ----------------------------------------------------------
    def execute(self, sql: str, params: Any = None) -> _Result:
        self.executed.append((sql, tuple(params) if params is not None else None))
        body = sql.strip().rstrip(";")
        params = tuple(params) if params is not None else ()

        # -- shared guard row (fixed literal, parameterized key) ----------
        if _UPSERT_GUARD_RE.match(body):
            key = str(params[0])
            self.guard[key] = self.guard.get(key, 0) + 1
            return _Result(rowcount=1)

        # -- guard / referrer queries -------------------------------------
        if _REFERRER_BASE_RE.match(body):
            pattern_id = str(params[0])
            base_matches = sorted(
                (a for a in self.archetypes if str(a.get("pattern_id")) == pattern_id),
                key=_order_key,
            )
            if not base_matches:
                return _Result()
            first = base_matches[0]
            return _Result([(first["id"], first["code"], first["status"])])

        if _REFERRER_VARIANT_RE.match(body):
            pattern_id = str(params[0])
            linked = self._linked_variants()
            variant_matches: list[tuple[dict[str, Any], dict[str, Any]]] = [
                (v, a) for v, a in linked if str(v.get("pattern_id")) == pattern_id
            ]
            variant_matches.sort(key=lambda pair: _linked_key(pair[0], pair[1]))
            if not variant_matches:
                return _Result()
            _, archetype = variant_matches[0]
            return _Result([(archetype["id"], archetype["code"], archetype["status"])])

        if _ACTIVE_VARIANT_REFS_RE.match(body):
            linked = self._linked_variants()
            active_matches: list[tuple[dict[str, Any], dict[str, Any]]] = [
                (v, a) for v, a in linked if str(a.get("status")) == "active"
            ]
            active_matches.sort(key=lambda pair: _linked_key(pair[0], pair[1]))
            return _Result(
                [(str(a["id"]), a["code"], v["pattern_id"]) for v, a in active_matches]
            )

        if _ACTIVE_CONDITIONS_RE.match(body):
            linked = self._linked_variants()
            condition_matches: list[tuple[dict[str, Any], dict[str, Any]]] = [
                (v, a) for v, a in linked if str(a.get("status")) == "active"
            ]
            condition_matches.sort(key=lambda pair: _linked_key(pair[0], pair[1]))
            return _Result(
                [
                    (str(a["id"]), a["code"], v.get("condition"))
                    for v, a in condition_matches
                ]
            )

        # -- counts / selects ----------------------------------------------
        count = _COUNT_RE.match(body)
        if count:
            rows = self._table_rows(count.group("table"))
            where = count.group("where")
            if where:
                rows, _ = self._apply_filters(rows, where, params)
            return _Result([(len(rows),)])

        variant_match = _SELECT_VARIANTS_RE.match(body)
        if variant_match:
            cols = _split_cols(variant_match.group("cols"))
            archetype_id = str(params[0])
            rows = sorted(
                (
                    v
                    for v in self.variants
                    if str(v.get("archetype_id")) == archetype_id
                ),
                key=lambda v: int(v.get("position", 0)),
            )
            return _Result([tuple(row.get(col) for col in cols) for row in rows])

        select = _SELECT_RE.match(body)
        if select:
            table = select.group("table")
            cols = _split_cols(select.group("cols"))
            rows = self._table_rows(table)
            where = select.group("where")
            idx = 0
            if where:
                rows, idx = self._apply_filters(rows, where, params)
            if re.search(r"ORDER\s+BY", body, re.IGNORECASE):
                rows = sorted(rows, key=_order_key)
            limit_group = select.group("limit")
            offset_group = select.group("offset")
            if limit_group is not None:
                if limit_group == "%s":
                    limit = int(params[idx])
                    idx += 1
                else:
                    limit = int(limit_group)
                offset = 0
                if offset_group is not None:
                    if offset_group == "%s":
                        offset = int(params[idx])
                        idx += 1
                    else:
                        offset = int(offset_group)
                rows = rows[offset : offset + limit]
            return _Result([tuple(row.get(col) for col in cols) for row in rows])

        # -- registry inserts (unique constraints enforced) ----------------
        insert = _INSERT_REGISTRY_RE.match(body)
        if insert:
            return self._insert_registry(insert, params)

        # -- outbox --------------------------------------------------------
        outbox_insert = _INSERT_OUTBOX_RE.match(body)
        if outbox_insert:
            cols = _split_cols(outbox_insert.group("cols"))
            exprs = _split_exprs(outbox_insert.group("ph"))
            row = _assign_row(cols, exprs, params, jsonb=_JSONB_COLUMNS)
            row.setdefault("published_at", None)
            self.outbox.append(row)
            return _Result(rowcount=1)

        if _MARK_PUBLISHED_RE.match(body):
            row_id = str(params[0])
            matched = 0
            for row in self.outbox:
                if str(row.get("id")) == row_id and row.get("published_at") is None:
                    row["published_at"] = self._ts()
                    matched += 1
            return _Result(rowcount=matched)

        # -- audit row (shared AuditWriter catalog shape) -------------------
        audit_insert = _INSERT_AUDIT_RE.match(body)
        if audit_insert:
            cols = _split_cols(audit_insert.group("cols"))
            exprs = _split_exprs(audit_insert.group("ph"))
            row = _assign_row(cols, exprs, params, jsonb=_JSONB_COLUMNS)
            row.setdefault("id", str(uuid.uuid4()))
            row.setdefault("recorded_at", self._ts())
            self.audit_records.append(row)
            return _Result(rowcount=1)

        # -- guarded retirement / content updates / variant replacement ----
        if _RETIRE_ARCHETYPE_RE.match(body):
            archetype_id = str(params[0])
            matched = 0
            for archetype in self.archetypes:
                if (
                    str(archetype.get("id")) == archetype_id
                    and archetype.get("status") == "active"
                ):
                    archetype["status"] = "retired"
                    archetype["updated_at"] = self._ts()
                    matched += 1
            return _Result(rowcount=matched)

        update_arch = _UPDATE_ARCHETYPE_RE.match(body)
        if update_arch:
            name, description, pattern_id, milestone, modifiers_json, archetype_id = (
                params
            )
            self._apply_update(
                self.archetypes,
                str(archetype_id),
                {
                    "name": name,
                    "description": description,
                    "pattern_id": pattern_id,
                    "ponr_milestone": milestone,
                    "applicable_modifiers": _decode_jsonb(modifiers_json),
                    "updated_at": self._ts(),
                },
            )
            return _Result(rowcount=1)

        if _UPDATE_MODIFIER_RE.match(body):
            name, description, effect, minimum, maximum, allowed_json, modifier_id = (
                params
            )
            self._apply_update(
                self.modifiers,
                str(modifier_id),
                {
                    "name": name,
                    "description": description,
                    "effect": effect,
                    "minimum": minimum,
                    "maximum": maximum,
                    "allowed_values": _decode_jsonb(allowed_json),
                    "updated_at": self._ts(),
                },
            )
            return _Result(rowcount=1)

        if _RETIRE_MODIFIER_RE.match(body):
            modifier_id = str(params[0])
            matched = 0
            for modifier in self.modifiers:
                if (
                    str(modifier.get("id")) == modifier_id
                    and modifier.get("status") == "active"
                ):
                    modifier["status"] = "retired"
                    modifier["updated_at"] = self._ts()
                    matched += 1
            return _Result(rowcount=matched)

        if _DELETE_VARIANTS_RE.match(body):
            archetype_id = str(params[0])
            before = len(self.variants)
            self.variants = [
                v for v in self.variants if str(v.get("archetype_id")) != archetype_id
            ]
            return _Result(rowcount=before - len(self.variants))

        # -- policy helper (identity coverage lookup / deny audit) ----------
        identity = self._identity_read(body, params)
        if identity is not None:
            return identity
        if body.lower().startswith("insert into identity_audit_entry"):
            self.identity_audit.append(tuple(params))
            return _Result(rowcount=1)

        raise AssertionError(f"RegistryDSQL: unrecognised SQL: {sql!r}")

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
    def _table_rows(self, table: str) -> list[dict[str, Any]]:
        if table == "service_catalog_archetype":
            return [dict(row) for row in self.archetypes]
        if table == "service_catalog_modifier":
            return [dict(row) for row in self.modifiers]
        raise AssertionError(f"RegistryDSQL: unsupported table {table!r}")

    def _linked_variants(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        archetype_by_id = {str(a.get("id")): a for a in self.archetypes}
        linked: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for variant in self.variants:
            archetype = archetype_by_id.get(str(variant.get("archetype_id")))
            if archetype is not None:
                linked.append((variant, archetype))
        return linked

    def _apply_filters(
        self,
        rows: list[dict[str, Any]],
        where: str,
        params: tuple[Any, ...],
    ) -> tuple[list[dict[str, Any]], int]:
        idx = 0
        for condition in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
            match = _WHERE_COND_RE.fullmatch(condition.strip())
            assert match, f"RegistryDSQL: unsupported WHERE {condition!r}"
            col = match.group("col")
            rhs = match.group("rhs")
            if rhs == "%s":
                value: Any = params[idx]
                idx += 1
            else:
                value = rhs[1:-1]
            rows = [row for row in rows if str(row.get(col)) == str(value)]
        return rows, idx

    def _insert_registry(
        self, match: re.Match[str], params: tuple[Any, ...]
    ) -> _Result:
        table = match.group("table")
        cols = _split_cols(match.group("cols"))
        exprs = _split_exprs(match.group("ph"))
        row = _assign_row(cols, exprs, params, jsonb=_JSONB_COLUMNS)
        row.setdefault("created_at", self._ts())
        row.setdefault("updated_at", self._ts())
        rows = self._table_rows_for_write(table)
        for columns, constraint in _UNIQUE_CONSTRAINTS.get(table, ()):
            if any(
                all(str(existing.get(col)) == str(row.get(col)) for col in columns)
                for existing in rows
            ):
                raise psycopg.errors.UniqueViolation(
                    f'duplicate key value violates unique constraint "{constraint}"'
                )
        rows.append(row)
        return _Result(rowcount=1)

    def _table_rows_for_write(self, table: str) -> list[dict[str, Any]]:
        if table == "service_catalog_archetype":
            return self.archetypes
        if table == "service_catalog_archetype_variant":
            return self.variants
        if table == "service_catalog_modifier":
            return self.modifiers
        raise AssertionError(f"RegistryDSQL: unsupported table {table!r}")

    def _apply_update(
        self,
        rows: list[dict[str, Any]],
        row_id: str,
        changes: dict[str, Any],
    ) -> None:
        for row in rows:
            if str(row.get("id")) == row_id:
                row.update(changes)


def _decode_jsonb(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _assign_row(
    cols: list[str],
    exprs: list[str],
    params: tuple[Any, ...],
    *,
    jsonb: frozenset[str],
) -> dict[str, Any]:
    if len(cols) != len(exprs):
        raise AssertionError(
            f"RegistryDSQL: {len(cols)} columns but {len(exprs)} value expressions"
        )
    row: dict[str, Any] = {}
    idx = 0
    for col, expr in zip(cols, exprs, strict=True):
        clean = expr.strip()
        if clean.split("::")[0].strip() == "%s":
            value = params[idx]
            idx += 1
            if col in jsonb and isinstance(value, str):
                value = json.loads(value)
            row[col] = value
        elif clean.startswith("'") and clean.endswith("'") and len(clean) >= 2:
            row[col] = clean[1:-1]
        else:
            raise AssertionError(
                f"RegistryDSQL: unsupported INSERT value expression {expr!r}"
            )
    if idx != len(params):
        raise AssertionError(
            f"RegistryDSQL: expected {idx} parameters, got {len(params)}"
        )
    return row


def _linked_key(
    variant: dict[str, Any], archetype: dict[str, Any]
) -> tuple[tuple[str, str], int]:
    return (_order_key(archetype), int(variant.get("position", 0)))


class _Txn:
    def __init__(self, conn: RegistryDSQL) -> None:
        self._conn = conn
        self._snapshot: (
            tuple[
                list[dict[str, Any]],
                list[dict[str, Any]],
                list[dict[str, Any]],
                list[dict[str, Any]],
                list[dict[str, Any]],
                list[tuple[Any, ...]],
                dict[str, int],
                dict[str, list[dict[str, Any]]],
            ]
            | None
        ) = None

    def __enter__(self) -> None:
        conn = self._conn
        self._snapshot = (
            [dict(row) for row in conn.archetypes],
            [dict(row) for row in conn.variants],
            [dict(row) for row in conn.modifiers],
            [dict(row) for row in conn.outbox],
            [dict(row) for row in conn.audit_records],
            list(conn.identity_audit),
            dict(conn.guard),
            {
                table: [dict(row) for row in rows]
                for table, rows in conn.identity.items()
            },
        )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_type is not None and self._snapshot is not None:
            (
                self._conn.archetypes,
                self._conn.variants,
                self._conn.modifiers,
                self._conn.outbox,
                self._conn.audit_records,
                self._conn.identity_audit,
                self._conn.guard,
                self._conn.identity,
            ) = self._snapshot
        self._snapshot = None


class RegistryProvider:
    """ConnectionProvider returning one fixed :class:`RegistryDSQL`."""

    def __init__(self, conn: RegistryDSQL) -> None:
        self.conn = conn

    def connect(self) -> RegistryDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


def test_registry_fakedb_group_coverage_resolves_through_shared_directory() -> None:
    """Self-test (add-user-groups, task 2.5): the registry fake answers the
    shared effective-coverage resolution (direct assignments ∪ group-covered
    customers) as ``galaxy_common.directory`` issues it."""
    from galaxy_common import directory

    fake = RegistryDSQL()
    fake.seed_customer_assignment("pm-1", "customer-a")
    fake.seed_group_membership("g-1", "pm-1")
    fake.seed_group_customers("g-1", ["customer-b"])
    provider = RegistryProvider(fake)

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
