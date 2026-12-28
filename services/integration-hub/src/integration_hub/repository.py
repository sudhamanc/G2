"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`.

Statements are composed through the validated ``galaxy_common.db`` helpers
(``select_from`` / ``count_from``) with module-constant identifiers and
``%s`` placeholders — values are always parameters, never interpolated into
the statement text (AGENTS.md §8.4; design §2.4, ADR-0033). The PATCH ``SET``
clause is built from a **fixed
identifier→expression dict** (the contract's closed mutable-field
allow-list): the identifiers are module constants, never user input, and
every value is a parameter — the SQL shape is deterministic for a given set
of present fields (the product-ordering fixed-condition pattern).

Transaction boundaries live in the service layer (``galaxy_common.db.
transaction`` wraps each work function with the bounded OCC retry):

- registry create/patch/delete write the entry row **and** the immutable
  ``hub_system_version`` audit row in one transaction (D6);
- mapping activation retires the previous active version and activates the
  target in one transaction (§2.4) — the one multi-row write;
- the openapi insert assigns the per-system version (max+1) in the same
  transaction, guarded by ``UNIQUE (system_id, version)``.

The jsonb config blobs travel as ``json.dumps`` strings (psycopg serializes
jsonb parameters); reads come back as Python objects from the connector.
Secret values never reach this module — the registry stores ARNs only (D12).
"""

from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from typing import Any

from galaxy_common.db import Executor, count_from, select_from

__all__ = [
    "ActivationOutcome",
    "activate_mapping",
    "count_mappings",
    "count_openapi_descriptions",
    "count_system_versions",
    "count_systems",
    "create_system",
    "insert_mapping",
    "insert_mapping_version",
    "insert_notification",
    "insert_openapi",
    "insert_system",
    "list_health_due",
    "list_mappings",
    "list_openapi_descriptions",
    "list_system_versions",
    "list_systems",
    "load_active_mapping",
    "load_caller_by_client_id",
    "load_caller_by_component",
    "load_mapping",
    "load_notification_by_triple",
    "load_openapi",
    "load_outbox_row",
    "load_system",
    "retire_mapping",
    "soft_delete_system",
    "update_health_status",
    "update_system",
]


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_SYSTEM_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "description",
    "kind",
    "mode",
    "base_url",
    "auth",
    "callback",
    "timeouts",
    "retry",
    "rate_limit",
    "operations",
    "health",
    "queue",
    "inbound",
    "health_status",
    "health_checked_at",
    "current_version",
    "created_at",
    "updated_at",
    "deleted_at",
)

_INSERT_SYSTEM = (
    "INSERT INTO hub_system "
    "(id, name, description, kind, mode, base_url, auth, callback, timeouts, "
    "retry, rate_limit, operations, health, queue, inbound) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_INSERT_SYSTEM_VERSION = (
    "INSERT INTO hub_system_version "
    "(system_id, version, action, snapshot, changed_fields, actor) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)

_SELECT_SYSTEM_BY_ID = select_from(
    _SYSTEM_COLUMNS,
    "hub_system",
    where=("id = %s", "deleted_at IS NULL"),
)
#: The soft-delete audit read: the just-deleted row is no longer visible to
#: the live read, so the snapshot comes from this deleted-inclusive read.
_SELECT_SYSTEM_ANY_BY_ID = select_from(
    _SYSTEM_COLUMNS, "hub_system", where=("id = %s",)
)

#: Fixed condition literals for the collection filters (values are parameters).
_SYSTEM_LIST_CONDITIONS: dict[str, str] = {"kind": "kind = %s", "mode": "mode = %s"}

#: The patchable columns (the contract's closed mutable-field allow-list;
#: ``id``/``kind`` are immutable, ``version``/``healthStatus``/timestamps are
#: read-only — TM-IH-25). Identifiers are module constants; values are
#: parameters. jsonb fields travel as ``json.dumps`` strings.
_PATCHABLE_COLUMNS: dict[str, str] = {
    "name": "name = %s",
    "description": "description = %s",
    "mode": "mode = %s",
    "baseUrl": "base_url = %s",
    "auth": "auth = %s",
    "callback": "callback = %s",
    "timeouts": "timeouts = %s",
    "retry": "retry = %s",
    "rateLimit": "rate_limit = %s",
    "operations": "operations = %s",
    "health": "health = %s",
    "queue": "queue = %s",
    "inbound": "inbound = %s",
}
_PATCHABLE_ORDER: tuple[str, ...] = (
    "name",
    "description",
    "mode",
    "baseUrl",
    "auth",
    "callback",
    "timeouts",
    "retry",
    "rateLimit",
    "operations",
    "health",
    "queue",
    "inbound",
)
#: The jsonb-resident patchable fields (serialized with ``json.dumps``).
_JSONB_PATCH_FIELDS: frozenset[str] = frozenset(
    {
        "auth",
        "callback",
        "timeouts",
        "retry",
        "rateLimit",
        "operations",
        "health",
        "queue",
        "inbound",
    }
)

_UPDATE_SYSTEM_CONTENT = (
    "UPDATE hub_system SET {sets}, current_version = current_version + 1, "
    "updated_at = now() WHERE id = %s AND deleted_at IS NULL"
)

_SOFT_DELETE_SYSTEM = (
    "UPDATE hub_system SET deleted_at = now(), updated_at = now(), "
    "current_version = current_version + 1 "
    "WHERE id = %s AND deleted_at IS NULL"
)

#: The revive update (IH-8.4-2): a soft-deleted row still occupies the
#: ``hub_system`` PK, so a recreation with the same id must UPDATE the
#: deleted row instead of inserting — content replaced wholesale,
#: ``deleted_at`` cleared, health reset, version incremented. The
#: ``deleted_at IS NOT NULL`` condition makes a concurrent revive lose
#: (rowcount 0 → the version insert collides → the service's 409).
_REVIVE_SYSTEM = (
    "UPDATE hub_system SET name = %s, description = %s, kind = %s, mode = %s, "
    "base_url = %s, auth = %s, callback = %s, timeouts = %s, retry = %s, "
    "rate_limit = %s, operations = %s, health = %s, queue = %s, inbound = %s, "
    "health_status = %s, health_checked_at = NULL, deleted_at = NULL, "
    "current_version = current_version + 1, updated_at = now() "
    "WHERE id = %s AND deleted_at IS NOT NULL"
)

_SYSTEM_VERSION_COLUMNS: tuple[str, ...] = (
    "system_id",
    "version",
    "action",
    "snapshot",
    "changed_fields",
    "actor",
    "created_at",
)
_SELECT_SYSTEM_VERSIONS = select_from(
    _SYSTEM_VERSION_COLUMNS,
    "hub_system_version",
    where=("system_id = %s",),
    order_by=("version DESC",),
    limit_offset=True,
)
_COUNT_SYSTEM_VERSIONS = "SELECT COUNT(*) FROM hub_system_version WHERE system_id = %s"

_MAPPING_COLUMNS: tuple[str, ...] = (
    "id",
    "version",
    "system_id",
    "direction",
    "status",
    "expression",
    "description",
    "created_by",
    "created_at",
    "activated_at",
    "retired_at",
)
_INSERT_MAPPING = (
    "INSERT INTO hub_mapping "
    "(id, version, system_id, direction, status, expression, description, "
    "created_by, activated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
#: The createMapping-with-status-active variant: ``activated_at = now()`` is
#: SQL (never a bound string); the proposed variant leaves it NULL.
_INSERT_MAPPING_ACTIVE = (
    "INSERT INTO hub_mapping "
    "(id, version, system_id, direction, status, expression, description, "
    "created_by, activated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())"
)
_SELECT_MAPPING_BY_ID_VERSION = select_from(
    _MAPPING_COLUMNS,
    "hub_mapping",
    where=("id = %s", "version = %s"),
)
_SELECT_ACTIVE_MAPPING = select_from(
    _MAPPING_COLUMNS,
    "hub_mapping",
    where=("id = %s", "status = %s"),
)
_MAPPING_LIST_CONDITIONS: dict[str, str] = {
    "system_id": "system_id = %s",
    "status": "status = %s",
    "id": "id = %s",
    "direction": "direction = %s",
}
_SELECT_MAX_MAPPING_VERSION = (
    "SELECT COALESCE(MAX(version), 0) FROM hub_mapping WHERE id = %s"
)
_RETIRE_ACTIVE_MAPPING = (
    "UPDATE hub_mapping SET status = %s, retired_at = now() "
    "WHERE id = %s AND status = %s"
)
_ACTIVATE_TARGET_MAPPING = (
    "UPDATE hub_mapping SET status = %s, activated_at = now() "
    "WHERE id = %s AND version = %s AND status = %s"
)
_RETIRE_TARGET_MAPPING = (
    "UPDATE hub_mapping SET status = %s, retired_at = now() "
    "WHERE id = %s AND version = %s AND status = %s"
)

_INSERT_OPENAPI = (
    "INSERT INTO hub_openapi "
    "(system_id, version, format, s3_key, checksum, size_bytes, uploaded_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_MAX_OPENAPI_VERSION = (
    "SELECT COALESCE(MAX(version), 0) FROM hub_openapi WHERE system_id = %s"
)
_OPENAPI_COLUMNS: tuple[str, ...] = (
    "id",
    "system_id",
    "version",
    "format",
    "s3_key",
    "checksum",
    "size_bytes",
    "uploaded_by",
    "created_at",
)
_SELECT_OPENAPI_BY_ID = select_from(_OPENAPI_COLUMNS, "hub_openapi", where=("id = %s",))
_SELECT_OPENAPI_BY_SYSTEM_VERSION = select_from(
    _OPENAPI_COLUMNS,
    "hub_openapi",
    where=("system_id = %s", "version = %s"),
)
_SELECT_OPENAPI_LIST = select_from(
    _OPENAPI_COLUMNS,
    "hub_openapi",
    where=("system_id = %s",),
    order_by=("version DESC",),
    limit_offset=True,
)
_COUNT_OPENAPI = "SELECT COUNT(*) FROM hub_openapi WHERE system_id = %s"

_SELECT_CALLER_BY_CLIENT_ID = (
    "SELECT component, client_id, mode, callback_url, receiver_secret_arn, "
    "function_arn, enabled, created_at, updated_at FROM hub_caller "
    "WHERE client_id = %s AND enabled = %s"
)
_SELECT_CALLER_BY_COMPONENT = (
    "SELECT component, client_id, mode, callback_url, receiver_secret_arn, "
    "function_arn, enabled, created_at, updated_at FROM hub_caller "
    "WHERE component = %s"
)

#: The health sweeper's due-query (design §6): live entries whose
#: ``health_checked_at + intervalMinutes <= now`` (or never checked). The
#: interval is per-entry registry data (jsonb ``health``), so the comparison
#: happens in SQL; the ``hub_system_health_due_idx`` async index serves the
#: ``deleted_at IS NULL`` + ``health_checked_at`` leg.
#:
#: **Recorded deviation (CR-05, review-code cycle 1):** AGENTS.md §8.4 says
#: every field filtered on should be a typed column, and this predicate reads
#: ``health ->> 'intervalMinutes'`` from jsonb. Promoting it to a typed
#: ``health_interval_minutes`` column is the rule-conformant fix, but it
#: requires a new migration whose byte-identical bundle copy lives in the
#: devops-owned migration lambda
#: (``infra/lambda/integration-hub-migrations/src/.../sql/``, parity-tested)
#: — a services-only migration would break the parity test and leave the
#: deployed bundle without the column. The deviation is accepted and
#: documented here: at showcase volumes (≤10 registry entries) the predicate
#: is a full scan of live entries with a cheap per-row jsonb read, the async
#: index still serves the ``deleted_at``/``health_checked_at`` leg, and the
#: sweeper runs once a minute. Promotion is a coordinated follow-up (backend
#: migration + devops bundle re-sync) — see board thread m-0369.
_SELECT_HEALTH_DUE = select_from(
    _SYSTEM_COLUMNS,
    "hub_system",
    where=(
        "deleted_at IS NULL",
        (
            "(health_checked_at IS NULL OR health_checked_at + "
            "make_interval(mins => (health ->> 'intervalMinutes')::int) <= %s)"
        ),
    ),
)

_UPDATE_HEALTH_STATUS = (
    "UPDATE hub_system SET health_status = %s, health_checked_at = %s WHERE id = %s"
)

# --------------------------------------------------------------------------
# Notification audit + dedupe, and the component outbox (add-appointment-
# flowback, design › Data model › 1; D4). Fixed literals; values are always
# parameters. The notification row is append-only — no UPDATE/DELETE path.
# --------------------------------------------------------------------------

_INSERT_NOTIFICATION = (
    "INSERT INTO hub_notification "
    "(system_id, external_ref, notification_id, outcome, event_type, event_id, "
    "payload_hash, correlation_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)

_NOTIFICATION_COLUMNS: tuple[str, ...] = (
    "id",
    "system_id",
    "external_ref",
    "notification_id",
    "outcome",
    "event_type",
    "event_id",
    "payload_hash",
    "correlation_id",
    "received_at",
)

#: The dedupe-hit branch's point read: the winning row for the triple (D4).
_SELECT_NOTIFICATION_BY_TRIPLE = select_from(
    _NOTIFICATION_COLUMNS,
    "hub_notification",
    where=("system_id = %s", "external_ref = %s", "notification_id = %s"),
)

_OUTBOX_COLUMNS: tuple[str, ...] = (
    "id",
    "aggregate_id",
    "event_type",
    "payload",
    "created_at",
    "published_at",
)

_SELECT_OUTBOX_BY_ID = select_from(_OUTBOX_COLUMNS, "hub_outbox", where=("id = %s",))


def _notification_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "system_id": str(row[1]),
        "external_ref": row[2],
        "notification_id": row[3],
        "outcome": str(row[4]),
        "event_type": row[5],
        "event_id": str(row[6]) if row[6] is not None else None,
        "payload_hash": str(row[7]),
        "correlation_id": str(row[8]),
        "received_at": _iso(row[9]),
    }


def _outbox_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "aggregate_id": str(row[1]),
        "event_type": str(row[2]),
        "payload": row[3] if isinstance(row[3], dict) else {},
        "created_at": _iso(row[4]),
        "published_at": _iso(row[5]),
    }


def insert_notification(
    conn: Executor,
    *,
    system_id: str,
    external_ref: str | None,
    notification_id: str | None,
    outcome: str,
    event_type: str | None,
    event_id: str | None,
    payload_hash: str,
    correlation_id: str,
) -> None:
    """Append one notification audit row (the delivered pattern: the row id
    comes from the DDL ``gen_random_uuid()`` default — the INSERT omits it).
    ``outcome`` is ``accepted`` (all three dedupe columns non-null, the closed
    model guarantees it) or ``rejected_mapping`` (the two reference columns may
    be null — the mapping may fail before either is extracted). The unique
    dedupe triple raises the connector's 23505 on a re-delivery (D4)."""
    conn.execute(
        _INSERT_NOTIFICATION,
        (
            system_id,
            external_ref,
            notification_id,
            outcome,
            event_type,
            event_id,
            payload_hash,
            correlation_id,
        ),
    )


def load_notification_by_triple(
    conn: Executor, *, system_id: str, external_ref: str, notification_id: str
) -> dict[str, Any] | None:
    """The dedupe-hit branch's point read: the winning row for the triple
    (None when the winner is not yet visible — a concurrent insert in flight)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_NOTIFICATION_BY_TRIPLE, (system_id, external_ref, notification_id)
        )
    )
    return _notification_from_row(rows[0]) if rows else None


def load_outbox_row(conn: Executor, row_id: str) -> dict[str, Any] | None:
    """One ``hub_outbox`` row by id (the dedupe-hit branch follows the audit
    row's ``event_id`` to the outbox row and its ``published_at``)."""
    rows = _rows_of(conn.execute(_SELECT_OUTBOX_BY_ID, (row_id,)))
    return _outbox_from_row(rows[0]) if rows else None


# --------------------------------------------------------------------------
# Row helpers
# --------------------------------------------------------------------------


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _rowcount_of(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) else 0


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _jsonb(value: Any) -> str:
    """Serialize a jsonb parameter (the config blobs travel as JSON strings)."""
    return json.dumps(value)


def _system_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "name": str(row[1]),
        "description": row[2],
        "kind": str(row[3]),
        "mode": str(row[4]),
        "base_url": str(row[5]),
        "auth": row[6] if isinstance(row[6], dict) else {},
        "callback": row[7] if isinstance(row[7], dict) else {},
        "timeouts": row[8] if isinstance(row[8], dict) else {},
        "retry": row[9] if isinstance(row[9], dict) else {},
        "rate_limit": row[10] if isinstance(row[10], dict) else {},
        "operations": row[11] if isinstance(row[11], list) else [],
        "health": row[12] if isinstance(row[12], dict) else {},
        "queue": row[13] if isinstance(row[13], dict) else None,
        "inbound": row[14] if isinstance(row[14], dict) else None,
        "health_status": str(row[15]),
        "health_checked_at": _iso(row[16]),
        "current_version": int(row[17]),
        "created_at": _iso(row[18]),
        "updated_at": _iso(row[19]),
        "deleted_at": _iso(row[20]),
    }


def _version_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "system_id": str(row[0]),
        "version": int(row[1]),
        "action": str(row[2]),
        "snapshot": row[3] if isinstance(row[3], dict) else {},
        "changed_fields": row[4] if isinstance(row[4], list) else [],
        "actor": str(row[5]),
        "created_at": _iso(row[6]),
    }


def _mapping_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "version": int(row[1]),
        "system_id": str(row[2]),
        "direction": str(row[3]),
        "status": str(row[4]),
        "expression": str(row[5]),
        "description": row[6],
        "created_by": str(row[7]),
        "created_at": _iso(row[8]),
        "activated_at": _iso(row[9]),
        "retired_at": _iso(row[10]),
    }


def _openapi_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "system_id": str(row[1]),
        "version": int(row[2]),
        "format": str(row[3]),
        "s3_key": str(row[4]),
        "checksum": str(row[5]),
        "size_bytes": int(row[6]),
        "uploaded_by": str(row[7]),
        "created_at": _iso(row[8]),
    }


def _caller_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "component": str(row[0]),
        "client_id": str(row[1]),
        "mode": str(row[2]),
        "callback_url": row[3],
        "receiver_secret_arn": row[4],
        "function_arn": row[5],
        "enabled": bool(row[6]),
        "created_at": _iso(row[7]),
        "updated_at": _iso(row[8]),
    }


def _filter_clauses(
    filters: dict[str, str], conditions: dict[str, str]
) -> tuple[list[str], list[Any]]:
    """The WHERE clauses + bound params for the present filters (fixed literals)."""
    clauses: list[str] = []
    params: list[Any] = []
    for key, clause in conditions.items():
        if key in filters:
            clauses.append(clause)
            params.append(filters[key])
    return clauses, params


# --------------------------------------------------------------------------
# Registry work functions (design §1, §2.1; D6)
# --------------------------------------------------------------------------


def insert_system(
    conn: Executor,
    *,
    entry: dict[str, Any],
    actor: str,
) -> int:
    """Insert the registry entry (version 1) **and** its audit row.

    The caller wraps this in one ``db.transaction`` (D6): the entry row and
    the ``created`` version row commit together. A duplicate ``id`` (live or
    deleted — the PK covers both) raises the connector's unique violation,
    which the service maps to ``409 StateConflict``. Returns the version
    (always 1 on create).
    """
    conn.execute(
        _INSERT_SYSTEM,
        (
            str(entry["id"]),
            str(entry["name"]),
            entry.get("description"),
            str(entry["kind"]),
            str(entry["mode"]),
            str(entry["base_url"]),
            _jsonb(entry["auth"]),
            _jsonb(entry["callback"]),
            _jsonb(entry["timeouts"]),
            _jsonb(entry["retry"]),
            _jsonb(entry["rate_limit"]),
            _jsonb(entry["operations"]),
            _jsonb(entry["health"]),
            _jsonb(entry["queue"]) if entry.get("queue") is not None else None,
            _jsonb(entry["inbound"]) if entry.get("inbound") is not None else None,
        ),
    )
    snapshot = {
        key: value
        for key, value in entry.items()
        if key not in {"health_status", "health_checked_at", "current_version"}
    }
    conn.execute(
        _INSERT_SYSTEM_VERSION,
        (
            str(entry["id"]),
            1,
            "created",
            _jsonb(snapshot),
            _jsonb(sorted(snapshot.keys())),
            actor,
        ),
    )
    return 1


def create_system(
    conn: Executor,
    *,
    entry: dict[str, Any],
    actor: str,
) -> int:
    """Create the registry entry (version 1) **or revive a soft-deleted row**
    with the same id (IH-8.4-2), in the caller's one transaction (D6).

    A soft-deleted row still occupies the ``hub_system`` PK, so a plain
    insert of a deleted id hits the unique violation (the service would map
    that to 409 and recreation could never succeed — breaking the demo's
    re-runnability claim). When the id exists but is soft-deleted, this
    revives the row instead: the content is replaced wholesale,
    ``deleted_at`` cleared, health reset and ``current_version`` incremented;
    the audit trail keeps the full history and gains a ``created`` row at
    the new version. A genuinely new id inserts as before (a duplicate of a
    **live** row raises the connector's unique violation → 409). Returns the
    version the entry now carries.
    """
    rows = _rows_of(conn.execute(_SELECT_SYSTEM_ANY_BY_ID, (str(entry["id"]),)))
    if rows and rows[0][20] is not None:  # deleted_at set — revive, not insert
        result = conn.execute(
            _REVIVE_SYSTEM,
            (
                str(entry["name"]),
                entry.get("description"),
                str(entry["kind"]),
                str(entry["mode"]),
                str(entry["base_url"]),
                _jsonb(entry["auth"]),
                _jsonb(entry["callback"]),
                _jsonb(entry["timeouts"]),
                _jsonb(entry["retry"]),
                _jsonb(entry["rate_limit"]),
                _jsonb(entry["operations"]),
                _jsonb(entry["health"]),
                _jsonb(entry["queue"]) if entry.get("queue") is not None else None,
                _jsonb(entry["inbound"]) if entry.get("inbound") is not None else None,
                "unknown",  # health_status reset — the new content is unverified
                str(entry["id"]),
            ),
        )
        if _rowcount_of(result) == 0:
            # A concurrent transaction revived the row between the read and
            # the update — the version insert below collides on the PK and
            # the service maps the unique violation to 409 (a concurrent
            # duplicate create). No further write here.
            pass
        new_version = int(rows[0][17]) + 1
        snapshot = {
            key: value
            for key, value in entry.items()
            if key not in {"health_status", "health_checked_at", "current_version"}
        }
        conn.execute(
            _INSERT_SYSTEM_VERSION,
            (
                str(entry["id"]),
                new_version,
                "created",
                _jsonb(snapshot),
                _jsonb(sorted(snapshot.keys())),
                actor,
            ),
        )
        return new_version
    return insert_system(conn, entry=entry, actor=actor)


def update_system(
    conn: Executor,
    *,
    system_id: str,
    fields: dict[str, Any],
    actor: str,
) -> bool:
    """Patch the entry and write the ``updated`` audit row (one transaction).

    ``fields`` carries only allow-listed keys (the service validates the
    closed PATCH allow-list before calling; unknown keys never reach here).
    The ``SET`` clause is built from the fixed :data:`_PATCHABLE_COLUMNS`
    dict in a fixed order — identifiers are constants, values are parameters.
    Returns False when no live row matched (the service maps that to 404).
    """
    sets: list[str] = []
    params: list[Any] = []
    for key in _PATCHABLE_ORDER:
        if key not in fields:
            continue
        sets.append(_PATCHABLE_COLUMNS[key])
        value = fields[key]
        params.append(_jsonb(value) if key in _JSONB_PATCH_FIELDS else value)
    if not sets:
        raise ValueError("update_system requires at least one patchable field")
    sql = _UPDATE_SYSTEM_CONTENT.replace("{sets}", ", ".join(sets))
    result = conn.execute(sql, (*params, system_id))
    if _rowcount_of(result) == 0:
        return False
    # The audit snapshot is the post-update entry content, read in the same
    # transaction (read-your-writes); the version is the incremented one.
    rows = _rows_of(conn.execute(_SELECT_SYSTEM_BY_ID, (system_id,)))
    if not rows:
        raise RuntimeError("hub_system row vanished mid-transaction")
    current = _system_from_row(rows[0])
    conn.execute(
        _INSERT_SYSTEM_VERSION,
        (
            system_id,
            current["current_version"],
            "updated",
            _jsonb(current),
            _jsonb(sorted(fields.keys())),
            actor,
        ),
    )
    return True


def soft_delete_system(conn: Executor, *, system_id: str, actor: str) -> bool:
    """Soft-delete the entry (``deleted_at``) and write the ``deleted`` audit
    row in one transaction. The version FK stays valid and the audit trail
    complete (design §2.1). Returns False when no live row matched."""
    result = conn.execute(_SOFT_DELETE_SYSTEM, (system_id,))
    if _rowcount_of(result) == 0:
        return False
    # The live read filters deleted_at IS NULL — the just-deleted row is no
    # longer visible, so the audit snapshot comes from the deleted-inclusive
    # read (same transaction, read-your-writes).
    deleted_rows = _rows_of(conn.execute(_SELECT_SYSTEM_ANY_BY_ID, (system_id,)))
    snapshot = _system_from_row(deleted_rows[0]) if deleted_rows else {"id": system_id}
    conn.execute(
        _INSERT_SYSTEM_VERSION,
        (
            system_id,
            snapshot.get("current_version", 1),
            "deleted",
            _jsonb(snapshot),
            _jsonb([]),
            actor,
        ),
    )
    return True


def load_system(conn: Executor, system_id: str) -> dict[str, Any] | None:
    """Load one **live** registry entry (``deleted_at IS NULL``)."""
    rows = _rows_of(conn.execute(_SELECT_SYSTEM_BY_ID, (system_id,)))
    return _system_from_row(rows[0]) if rows else None


def list_systems(
    conn: Executor,
    *,
    kind: str | None = None,
    mode: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Live entries with the ``kind``/``mode`` filters, paginated."""
    filters: dict[str, str] = {}
    if kind is not None:
        filters["kind"] = kind
    if mode is not None:
        filters["mode"] = mode
    clauses, params = _filter_clauses(filters, _SYSTEM_LIST_CONDITIONS)
    sql = select_from(
        _SYSTEM_COLUMNS,
        "hub_system",
        where=("deleted_at IS NULL", *clauses),
        order_by=("id",),
        limit_offset=True,
    )
    rows = _rows_of(conn.execute(sql, (*params, limit, offset)))
    return [_system_from_row(row) for row in rows]


def count_systems(
    conn: Executor, *, kind: str | None = None, mode: str | None = None
) -> int:
    filters: dict[str, str] = {}
    if kind is not None:
        filters["kind"] = kind
    if mode is not None:
        filters["mode"] = mode
    clauses, params = _filter_clauses(filters, _SYSTEM_LIST_CONDITIONS)
    sql = count_from("hub_system", where=("deleted_at IS NULL", *clauses))
    rows = _rows_of(conn.execute(sql, tuple(params)))
    return int(rows[0][0]) if rows else 0


def list_system_versions(
    conn: Executor, *, system_id: str, offset: int = 0, limit: int = 50
) -> list[dict[str, Any]]:
    """The audit trail: version rows newest first (D6)."""
    rows = _rows_of(conn.execute(_SELECT_SYSTEM_VERSIONS, (system_id, limit, offset)))
    return [_version_from_row(row) for row in rows]


def count_system_versions(conn: Executor, *, system_id: str) -> int:
    rows = _rows_of(conn.execute(_COUNT_SYSTEM_VERSIONS, (system_id,)))
    return int(rows[0][0]) if rows else 0


# --------------------------------------------------------------------------
# Mapping work functions (design §3.6, §2.4)
# --------------------------------------------------------------------------


def insert_mapping(
    conn: Executor,
    *,
    mapping_id: str,
    system_id: str,
    direction: str,
    status: str,
    expression: str,
    actor: str,
    description: str | None = None,
) -> int:
    """Insert mapping version 1 with the given lifecycle status.

    ``status`` is ``proposed`` (the default — the future agent's write path)
    or ``active`` (createMapping may activate immediately; a brand-new
    mapping id has no previous active version, so no retire write is needed).
    Returns the version (always 1).
    """
    params: tuple[Any, ...] = (
        mapping_id,
        1,
        system_id,
        direction,
        status,
        expression,
        description,
        actor,
    )
    if status == "active":
        conn.execute(_INSERT_MAPPING_ACTIVE, params)
    else:
        conn.execute(_INSERT_MAPPING, (*params, None))
    return 1


def insert_mapping_version(
    conn: Executor,
    *,
    mapping_id: str,
    system_id: str,
    direction: str,
    expression: str,
    actor: str,
    description: str | None = None,
) -> int:
    """Insert the next ``proposed`` version (max+1 assigned in the same
    transaction; the PK ``(id, version)`` guards a concurrent insert). The
    current active version is untouched (spec: "a new mapping version does
    not mutate the old one")."""
    rows = _rows_of(conn.execute(_SELECT_MAX_MAPPING_VERSION, (mapping_id,)))
    next_version = (int(rows[0][0]) if rows else 0) + 1
    conn.execute(
        _INSERT_MAPPING,
        (
            mapping_id,
            next_version,
            system_id,
            direction,
            "proposed",
            expression,
            description,
            actor,
            None,
        ),
    )
    return next_version


def load_mapping(
    conn: Executor, mapping_id: str, version: int
) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_MAPPING_BY_ID_VERSION, (mapping_id, version)))
    return _mapping_from_row(rows[0]) if rows else None


def load_active_mapping(conn: Executor, mapping_id: str) -> dict[str, Any] | None:
    """The **active** version of a mapping (resolved at call time, no cache —
    D6/§3.6). None when the mapping has no active version (the invoke path
    classifies that ``mapping-not-active``)."""
    rows = _rows_of(conn.execute(_SELECT_ACTIVE_MAPPING, (mapping_id, "active")))
    return _mapping_from_row(rows[0]) if rows else None


def list_mappings(
    conn: Executor,
    *,
    system_id: str | None = None,
    status: str | None = None,
    mapping_id: str | None = None,
    direction: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> list[dict[str, Any]]:
    filters: dict[str, str] = {}
    if system_id is not None:
        filters["system_id"] = system_id
    if status is not None:
        filters["status"] = status
    if mapping_id is not None:
        filters["id"] = mapping_id
    if direction is not None:
        filters["direction"] = direction
    clauses, params = _filter_clauses(filters, _MAPPING_LIST_CONDITIONS)
    sql = select_from(
        _MAPPING_COLUMNS,
        "hub_mapping",
        where=clauses,
        order_by=("id", "version"),
        limit_offset=True,
    )
    rows = _rows_of(conn.execute(sql, (*params, limit, offset)))
    return [_mapping_from_row(row) for row in rows]


def count_mappings(
    conn: Executor,
    *,
    system_id: str | None = None,
    status: str | None = None,
    mapping_id: str | None = None,
    direction: str | None = None,
) -> int:
    filters: dict[str, str] = {}
    if system_id is not None:
        filters["system_id"] = system_id
    if status is not None:
        filters["status"] = status
    if mapping_id is not None:
        filters["id"] = mapping_id
    if direction is not None:
        filters["direction"] = direction
    clauses, params = _filter_clauses(filters, _MAPPING_LIST_CONDITIONS)
    sql = count_from("hub_mapping", where=clauses)
    rows = _rows_of(conn.execute(sql, tuple(params)))
    return int(rows[0][0]) if rows else 0


class ActivationOutcome(Enum):
    """The activation result the service maps to the API response."""

    ACTIVATED = "activated"
    NOT_FOUND = "not-found"
    NOT_PROPOSED = "not-proposed"


def activate_mapping(
    conn: Executor, *, mapping_id: str, version: int
) -> ActivationOutcome:
    """The §2.4 activation transaction: retire the previous active version
    and activate the target **in one transaction** (the caller wraps it in
    ``db.transaction`` — an OCC conflict retries the whole transaction; two
    concurrent activations serialize, the loser re-reads and re-evaluates).

    The target must be ``proposed`` (activating anything else is ``409
    StateConflict`` — the service maps :attr:`ActivationOutcome.NOT_PROPOSED`);
    the check runs **before** any write so a rejected activation never
    retires the current active version.
    """
    target = load_mapping(conn, mapping_id, version)
    if target is None:
        return ActivationOutcome.NOT_FOUND
    if target["status"] != "proposed":
        return ActivationOutcome.NOT_PROPOSED
    conn.execute(_RETIRE_ACTIVE_MAPPING, ("retired", mapping_id, "active"))
    result = conn.execute(
        _ACTIVATE_TARGET_MAPPING, ("active", mapping_id, version, "proposed")
    )
    if _rowcount_of(result) == 0:
        # A concurrent transaction changed the target between the check and
        # the write — the caller's OCC retry re-runs this whole function.
        return ActivationOutcome.NOT_PROPOSED
    return ActivationOutcome.ACTIVATED


def retire_mapping(conn: Executor, *, mapping_id: str, version: int) -> bool:
    """Retire one **active** version. Returns False when the version is not
    active (the service maps that to ``409 StateConflict`` — retiring with
    no active version)."""
    result = conn.execute(
        _RETIRE_TARGET_MAPPING, ("retired", mapping_id, version, "active")
    )
    return _rowcount_of(result) > 0


# --------------------------------------------------------------------------
# OpenAPI metadata work functions (design §7, D14)
# --------------------------------------------------------------------------


def insert_openapi(
    conn: Executor,
    *,
    system_id: str,
    format: str,
    s3_key: str,
    checksum: str,
    size_bytes: int,
    uploaded_by: str,
) -> int:
    """Insert the upload metadata with the per-system version (max+1)
    assigned **in the same transaction**; ``UNIQUE (system_id, version)``
    makes a concurrent duplicate insert fail (the service retries or maps
    the conflict). Returns the assigned version."""
    rows = _rows_of(conn.execute(_SELECT_MAX_OPENAPI_VERSION, (system_id,)))
    version = (int(rows[0][0]) if rows else 0) + 1
    conn.execute(
        _INSERT_OPENAPI,
        (system_id, version, format, s3_key, checksum, size_bytes, uploaded_by),
    )
    return version


def load_openapi(conn: Executor, openapi_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_OPENAPI_BY_ID, (openapi_id,)))
    return _openapi_from_row(rows[0]) if rows else None


def load_openapi_by_system_version(
    conn: Executor, system_id: str, version: int
) -> dict[str, Any] | None:
    rows = _rows_of(
        conn.execute(_SELECT_OPENAPI_BY_SYSTEM_VERSION, (system_id, version))
    )
    return _openapi_from_row(rows[0]) if rows else None


def list_openapi_descriptions(
    conn: Executor, *, system_id: str, offset: int = 0, limit: int = 50
) -> list[dict[str, Any]]:
    rows = _rows_of(conn.execute(_SELECT_OPENAPI_LIST, (system_id, limit, offset)))
    return [_openapi_from_row(row) for row in rows]


def count_openapi_descriptions(conn: Executor, *, system_id: str) -> int:
    rows = _rows_of(conn.execute(_COUNT_OPENAPI, (system_id,)))
    return int(rows[0][0]) if rows else 0


# --------------------------------------------------------------------------
# Caller registry + health work functions (design §3.1/§3.2, §6)
# --------------------------------------------------------------------------


def load_caller_by_client_id(conn: Executor, client_id: str) -> dict[str, Any] | None:
    """The seam's ``hub_caller`` gate: the **enabled** caller row for a
    verified M2M ``client_id`` (None → ``403 CallerNotRegistered``)."""
    rows = _rows_of(conn.execute(_SELECT_CALLER_BY_CLIENT_ID, (client_id, True)))
    return _caller_from_row(rows[0]) if rows else None


def load_caller_by_component(conn: Executor, component: str) -> dict[str, Any] | None:
    """The caller row by component (the delivery path resolves the caller's
    registered callback URL + receiver-secret ARN)."""
    rows = _rows_of(conn.execute(_SELECT_CALLER_BY_COMPONENT, (component,)))
    return _caller_from_row(rows[0]) if rows else None


def list_health_due(conn: Executor, *, now: datetime) -> list[dict[str, Any]]:
    """Live entries due for a health check (design §6): ``health_checked_at
    IS NULL OR health_checked_at + intervalMinutes <= now``. The interval is
    per-entry registry data (jsonb ``health``); the default (5 minutes) is
    the entry's own value, so an interval change takes effect on the next
    tick with no deploy. (The jsonb read in the due-query is a recorded
    deviation — see the ``_SELECT_HEALTH_DUE`` comment, CR-05.)"""
    rows = _rows_of(conn.execute(_SELECT_HEALTH_DUE, (now,)))
    return [_system_from_row(row) for row in rows]


def update_health_status(
    conn: Executor, *, system_id: str, health_status: str, checked_at: datetime
) -> bool:
    """Single-row health-status update from the sweeper (``health_status``/
    ``health_checked_at`` are only written here; an admin patch conflict
    retries via the OCC wrapper — design §2.4)."""
    result = conn.execute(_UPDATE_HEALTH_STATUS, (health_status, checked_at, system_id))
    return _rowcount_of(result) > 0
