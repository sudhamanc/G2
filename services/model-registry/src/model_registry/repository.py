"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`
(design §2 — task 2.2).

Every function takes the transaction's ``Executor`` and runs **inside** the
caller's ``db.transaction`` (bounded OCC retry lives in the library). Rules
honored throughout (AGENTS.md §8.4):

- parameterized SQL only — identifiers are static literals, values are
  parameters (never interpolated);
- the natural-key inserts (profile ``name``, binding ``agent``) carry their
  unique constraints: a ``UniqueViolation`` (SQLSTATE 23505) **aborts the
  transaction and propagates** — it is **not** retried (a retry would hit the
  same violation) and **not** converted inside the aborted transaction
  (party-account test-4); the handler maps it to the documented ``409``
  naming the existing record (design §2 OCC hot spots);
- the delete-protection reference checks are plain SELECTs on the typed
  columns (``binding.profile_name``, ``profile.fallback_profile_name``);
- the outbox publish mark is the conditional
  ``UPDATE … WHERE id = %s AND published_at IS NULL`` (OCC-safe by
  construction — the event-hub sweeper's pattern).

Rows are returned as plain dicts (the handlers map them to TMF resources);
the ``jsonb`` columns (``changed_fields``, the outbox ``payload``) come back
parsed by psycopg.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from galaxy_common.db import Executor, _rows_of
from galaxy_common.secrets import assert_no_secrets

__all__ = [
    "bindings_referencing_profile",
    "delete_binding",
    "delete_profile",
    "get_audit_by_id",
    "get_binding_by_id",
    "get_profile_by_id",
    "get_profile_by_name",
    "insert_audit",
    "insert_binding",
    "insert_profile",
    "list_audit",
    "list_bindings",
    "list_profiles",
    "mark_outbox_published",
    "profiles_referencing_fallback",
    "set_profile_state",
    "update_binding_profile_name",
    "update_profile",
]

# --------------------------------------------------------------------------
# Row mapping helpers
# --------------------------------------------------------------------------


def _row_to_dict(columns: tuple[str, ...], row: tuple[Any, ...]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


_PROFILE_COLUMNS = (
    "id",
    "name",
    "provider",
    "base_url",
    "model_id",
    "auth_type",
    "secret_reference",
    "timeout_seconds",
    "max_tokens",
    "fallback_profile_name",
    "state",
    "created_at",
    "updated_at",
)
_SELECT_PROFILE = (
    "SELECT id, name, provider, base_url, model_id, auth_type, secret_reference, "
    "timeout_seconds, max_tokens, fallback_profile_name, state, created_at, "
    "updated_at FROM model_registry_profile"
)

_BINDING_COLUMNS = ("id", "agent", "profile_name", "created_at", "updated_at")
_SELECT_BINDING = (
    "SELECT id, agent, profile_name, created_at, updated_at FROM model_registry_binding"
)

_AUDIT_COLUMNS = (
    "id",
    "actor",
    "actor_kind",
    "action",
    "target_type",
    "target_id",
    "target_name",
    "changed_fields",
    "correlation_id",
    "created_at",
)
_SELECT_AUDIT = (
    "SELECT id, actor, actor_kind, action, target_type, target_id, target_name, "
    "changed_fields, correlation_id, created_at FROM model_registry_audit"
)

#: The mutable profile columns a merge-patch may address (the contract ›
#: ModelProfileUpdate properties; ``name`` and ``state`` are immutable — D8).
_PATCHABLE_PROFILE_COLUMNS: dict[str, str] = {
    "provider": "provider",
    "baseUrl": "base_url",
    "modelId": "model_id",
    "authType": "auth_type",
    "secretReference": "secret_reference",
    "timeoutSeconds": "timeout_seconds",
    "maxTokens": "max_tokens",
    "fallbackProfileName": "fallback_profile_name",
}


# --------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------


def insert_profile(
    conn: Executor,
    *,
    name: str,
    provider: str,
    base_url: str,
    model_id: str,
    auth_type: str,
    secret_reference: str,
    timeout_seconds: int,
    max_tokens: int,
    fallback_profile_name: str | None,
) -> dict[str, Any]:
    """INSERT one profile row and return it.

    A duplicate ``name`` raises ``psycopg.errors.UniqueViolation`` (SQLSTATE
    23505), which **aborts the transaction and propagates** — the handler maps
    it to the documented 409 naming the existing profile (design §2; not
    retried, never converted inside the aborted transaction).
    """
    profile_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO model_registry_profile "
        "(id, name, provider, base_url, model_id, auth_type, secret_reference, "
        "timeout_seconds, max_tokens, fallback_profile_name, state) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active')",
        (
            profile_id,
            name,
            provider,
            base_url,
            model_id,
            auth_type,
            secret_reference,
            timeout_seconds,
            max_tokens,
            fallback_profile_name,
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_PROFILE + " WHERE id = %s", (profile_id,)))
    return _row_to_dict(_PROFILE_COLUMNS, rows[0])


def get_profile_by_id(conn: Executor, profile_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_PROFILE + " WHERE id = %s", (profile_id,)))
    return _row_to_dict(_PROFILE_COLUMNS, rows[0]) if rows else None


def get_profile_by_name(conn: Executor, name: str) -> dict[str, Any] | None:
    """The resolution read (design §3 step 2: ``WHERE name = %s``)."""
    rows = _rows_of(conn.execute(_SELECT_PROFILE + " WHERE name = %s", (name,)))
    return _row_to_dict(_PROFILE_COLUMNS, rows[0]) if rows else None


def list_profiles(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    state: str | None = None,
    provider: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The profile collection (filters on the typed ``state``/``provider``
    columns; stable paging on ``created_at`` with an ``id`` tie-breaker)."""
    where: list[str] = []
    params: list[Any] = []
    if state is not None:
        where.append("state = %s")
        params.append(state)
    if provider is not None:
        where.append("provider = %s")
        params.append(provider)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total_rows = _rows_of(
        conn.execute("SELECT COUNT(*) FROM model_registry_profile" + clause, params)
    )
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_PROFILE + clause + " ORDER BY created_at, id LIMIT %s OFFSET %s",
            [*params, limit, offset],
        )
    )
    return total, [_row_to_dict(_PROFILE_COLUMNS, row) for row in rows]


def update_profile(
    conn: Executor,
    profile_id: str,
    patch: dict[str, Any],
) -> dict[str, Any] | None:
    """Apply a merge-patch to one profile's mutable columns; return the row.

    ``patch`` keys are the contract's camelCase field names; the SET clause is
    built from the **static** :data:`_PATCHABLE_PROFILE_COLUMNS` map (never
    user input — parameterized values only). ``name`` and ``state`` are not
    patchable (D8). Returns None when no row matches.
    """
    assignments: list[str] = []
    params: list[Any] = []
    for field, column in _PATCHABLE_PROFILE_COLUMNS.items():
        if field in patch:
            assignments.append(f"{column} = %s")
            params.append(patch[field])
    if not assignments:
        return get_profile_by_id(conn, profile_id)
    params.append(profile_id)
    conn.execute(
        "UPDATE model_registry_profile SET "
        + ", ".join(assignments)
        + ", updated_at = now() WHERE id = %s",
        params,
    )
    return get_profile_by_id(conn, profile_id)


def set_profile_state(
    conn: Executor, profile_id: str, state: str, *, expected_state: str
) -> dict[str, Any] | None:
    """The activate/deactivate state transition (a distinct, audited, evented
    change — D8), **guarded on the expected current state** (review-code-4):
    ``UPDATE … WHERE id = %s AND state = %s`` — a zero-rowcount result means
    the row vanished or a concurrent transition already changed the state,
    and the caller reports the accurate outcome instead of writing a second
    transition (one audit row + one event per logical change). Returns None
    when the guard matched no row."""
    result = conn.execute(
        "UPDATE model_registry_profile SET state = %s, updated_at = now() "
        "WHERE id = %s AND state = %s",
        (state, profile_id, expected_state),
    )
    if not _deleted(result):
        return None
    return get_profile_by_id(conn, profile_id)


def delete_profile(conn: Executor, profile_id: str) -> bool:
    """DELETE one profile row; True when a row was removed. The caller runs
    the delete-protection reference checks **before** calling this (design
    §2: the 409 names the referencing records)."""
    result = conn.execute(
        "DELETE FROM model_registry_profile WHERE id = %s", (profile_id,)
    )
    return _deleted(result)


def _deleted(result: Any) -> bool:
    """True when a DELETE/UPDATE affected a row (psycopg rowcount or a fake)."""
    rowcount = getattr(result, "rowcount", None)
    if isinstance(rowcount, int):
        return rowcount > 0
    return False


# --------------------------------------------------------------------------
# Bindings
# --------------------------------------------------------------------------


def insert_binding(conn: Executor, *, agent: str, profile_name: str) -> dict[str, Any]:
    """INSERT one binding row and return it. A duplicate ``agent`` raises
    ``psycopg.errors.UniqueViolation`` (the handler maps it to the documented
    409 — design §2)."""
    binding_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO model_registry_binding (id, agent, profile_name) "
        "VALUES (%s, %s, %s)",
        (binding_id, agent, profile_name),
    )
    rows = _rows_of(conn.execute(_SELECT_BINDING + " WHERE id = %s", (binding_id,)))
    return _row_to_dict(_BINDING_COLUMNS, rows[0])


def get_binding_by_id(conn: Executor, binding_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_BINDING + " WHERE id = %s", (binding_id,)))
    return _row_to_dict(_BINDING_COLUMNS, rows[0]) if rows else None


def list_bindings(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    agent: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The binding collection (the ``agent`` filter is the runtime's lookup —
    design §6)."""
    where: list[str] = []
    params: list[Any] = []
    if agent is not None:
        where.append("agent = %s")
        params.append(agent)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total_rows = _rows_of(
        conn.execute("SELECT COUNT(*) FROM model_registry_binding" + clause, params)
    )
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_BINDING + clause + " ORDER BY created_at, id LIMIT %s OFFSET %s",
            [*params, limit, offset],
        )
    )
    return total, [_row_to_dict(_BINDING_COLUMNS, row) for row in rows]


def update_binding_profile_name(
    conn: Executor, binding_id: str, profile_name: str
) -> dict[str, Any] | None:
    """The rebind: UPDATE ``profile_name`` (the ``agent`` is immutable — D5).
    Returns None when no row matches."""
    conn.execute(
        "UPDATE model_registry_binding SET profile_name = %s, updated_at = now() "
        "WHERE id = %s",
        (profile_name, binding_id),
    )
    return get_binding_by_id(conn, binding_id)


def delete_binding(conn: Executor, binding_id: str) -> bool:
    """DELETE one binding row; True when a row was removed."""
    result = conn.execute(
        "DELETE FROM model_registry_binding WHERE id = %s", (binding_id,)
    )
    return _deleted(result)


# --------------------------------------------------------------------------
# Delete-protection reference checks (design §2)
# --------------------------------------------------------------------------


def bindings_referencing_profile(
    conn: Executor, profile_name: str
) -> list[dict[str, Any]]:
    """The bindings whose ``profile_name`` is ``profile_name`` (the 409 names
    the referencing agents)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_BINDING + " WHERE profile_name = %s ORDER BY created_at, id",
            (profile_name,),
        )
    )
    return [_row_to_dict(_BINDING_COLUMNS, row) for row in rows]


def profiles_referencing_fallback(
    conn: Executor, profile_name: str
) -> list[dict[str, Any]]:
    """The profiles whose ``fallback_profile_name`` is ``profile_name`` (the
    409 names the referencing profiles)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_PROFILE
            + " WHERE fallback_profile_name = %s ORDER BY created_at, id",
            (profile_name,),
        )
    )
    return [_row_to_dict(_PROFILE_COLUMNS, row) for row in rows]


# --------------------------------------------------------------------------
# Audit (design §8)
# --------------------------------------------------------------------------


def insert_audit(
    conn: Executor,
    *,
    actor: str,
    actor_kind: str,
    action: str,
    target_type: str,
    target_id: str,
    target_name: str | None,
    changed_fields: list[dict[str, Any]] | None,
    correlation_id: str,
) -> dict[str, Any]:
    """INSERT one audit row and return it. ``changed_fields`` is the opaque
    jsonb (never indexed — DSQL rule 5). The payload is guarded with
    ``assert_no_secrets`` **before** the row is written (fail closed — T-6:
    no audit row can carry a credential-shaped value; a ``secretReference``
    change records the old/new reference identifiers, never a value)."""
    if changed_fields is not None:
        assert_no_secrets(
            {"changedFields": changed_fields}, context="audit changed_fields"
        )
    audit_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO model_registry_audit "
        "(id, actor, actor_kind, action, target_type, target_id, target_name, "
        "changed_fields, correlation_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            audit_id,
            actor,
            actor_kind,
            action,
            target_type,
            target_id,
            target_name,
            json.dumps(changed_fields) if changed_fields is not None else None,
            correlation_id,
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_AUDIT + " WHERE id = %s", (audit_id,)))
    return _row_to_dict(_AUDIT_COLUMNS, rows[0])


def get_audit_by_id(conn: Executor, audit_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_AUDIT + " WHERE id = %s", (audit_id,)))
    return _row_to_dict(_AUDIT_COLUMNS, rows[0]) if rows else None


def list_audit(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    target_type: str | None = None,
    target_id: str | None = None,
    action: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The audit collection — **newest first** (``created_at DESC`` with an
    ``id`` tie-breaker — CR-6 stable paging); filters on the typed columns."""
    where: list[str] = []
    params: list[Any] = []
    if target_type is not None:
        where.append("target_type = %s")
        params.append(target_type)
    if target_id is not None:
        where.append("target_id = %s")
        params.append(target_id)
    if action is not None:
        where.append("action = %s")
        params.append(action)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total_rows = _rows_of(
        conn.execute("SELECT COUNT(*) FROM model_registry_audit" + clause, params)
    )
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_AUDIT
            + clause
            + " ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
            [*params, limit, offset],
        )
    )
    return total, [_row_to_dict(_AUDIT_COLUMNS, row) for row in rows]


# --------------------------------------------------------------------------
# Outbox publish mark (conditional — OCC-safe by construction)
# --------------------------------------------------------------------------


def mark_outbox_published(conn: Executor, row_id: str) -> None:
    """``UPDATE … WHERE id = %s AND published_at IS NULL`` — the conditional
    publish mark (OCC-safe by construction: a concurrent publisher or the
    sweeper marking the same row cannot double-publish — the second UPDATE
    matches no row; and a double-publish is effect-free anyway, consumers
    dedupe on ``eventId``)."""
    conn.execute(
        "UPDATE model_registry_outbox SET published_at = now() "
        "WHERE id = %s AND published_at IS NULL",
        (row_id,),
    )
