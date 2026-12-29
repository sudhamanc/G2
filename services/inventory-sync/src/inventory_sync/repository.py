"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`.

Statements that interpolate identifiers (column lists, tables) are composed
through the validated ``galaxy_common.db`` helpers (``select_from``,
``count_from`` — design §E.1(a)/(b), ADR-0033): identifiers are checked
fail-closed before SQL text exists and clause fragments stay fixed literals.
Every statement carries ``%s`` placeholders — values are always parameters,
never interpolated into the statement text (AGENTS.md §8.4; threat-model
T-7). The ``fields=`` selection is a **post-query projection** applied in the
handler modules — it never reaches the SQL text; the
``state``/``orderId``/``orderItemId``/``inventoryType`` filters and the
``{id}`` path values are bound parameters; the jsonb ``payload`` is never
filtered on.

**Guarded transitions** (design §2/§3.1): every state change is a single
atomic ``UPDATE … SET … WHERE id = %s AND state = <expected>`` and the
work function returns whether a row was affected (``cursor.rowcount``) — the
caller maps a lost race to a clean no-op (already in the target state) or a
409, never a double projection change or double event.

The ``UNIQUE(idempotency_key)`` violation on insert raises
``psycopg.errors.UniqueViolation`` — **non-retryable by design**: the caller
(``accept.py``) rolls back, loads the original instruction and returns the
original result (the cross-entry guard, D3).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from galaxy_common.db import Executor, count_from, select_from

__all__ = [
    "cancel_accepted",
    "cancel_adoption_batch",
    "clear_projection_in_flight",
    "confirm_from_accepted",
    "confirm_from_sent",
    "confirm_projection",
    "count_adoption_entries",
    "extend_deadline",
    "insert_adoption_batch",
    "insert_adoption_entry",
    "insert_adoption_projection",
    "insert_fallout",
    "insert_update",
    "list_adoption_batches",
    "list_adoption_entries",
    "list_adoption_entries_for_batch",
    "list_assignments",
    "list_due",
    "list_due_adoption_entries",
    "list_fallout",
    "list_in_progress_adoption_batches",
    "list_projections",
    "list_updates",
    "load_adoption_batch",
    "load_adoption_batch_by_idempotency_key",
    "load_adoption_entry",
    "load_adoption_entry_by_external_ref",
    "load_adoption_entry_by_idempotency_key",
    "load_assignment",
    "load_fallout",
    "load_projection",
    "load_projection_by_grain",
    "load_update",
    "load_update_by_external_ref",
    "load_update_by_idempotency_key",
    "mark_adoption_batch_in_progress",
    "mark_adoption_entry_adopted",
    "mark_adoption_entry_dispatched",
    "mark_adoption_entry_failed",
    "mark_failed",
    "mark_sent",
    "record_adoption_entry_retryable_failure",
    "record_retryable_failure",
    "reenter_adoption_batch_in_progress",
    "replace_assignment",
    "requeue_adoption_entry",
    "resolve_open_fallout",
    "resolve_open_fallout_for_entry",
    "retry_failed_to_sent",
    "rollup_adoption_batch",
    "stamp_adoption_batch_dispatched",
    "upsert_projection_pending",
]


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_UPDATE_COLUMNS: tuple[str, ...] = (
    "id",
    "idempotency_key",
    "inventory_type",
    "action",
    "order_id",
    "order_item_id",
    "site_id",
    "inventory_item_id",
    "payload",
    "state",
    "attempts",
    "assigned_system_id",
    "external_ref",
    "last_error",
    "confirmation_id",
    "created_at",
    "updated_at",
    "sent_at",
    "confirmed_at",
    "cancelled_at",
    "confirm_by",
)

_INSERT_UPDATE = (
    "INSERT INTO inventory_update "
    "(id, idempotency_key, inventory_type, action, order_id, order_item_id, "
    "site_id, inventory_item_id, payload, state, attempts, assigned_system_id, "
    "confirm_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_SELECT_UPDATE_BY_ID = select_from(
    _UPDATE_COLUMNS, "inventory_update", where=("id = %s",)
)
_SELECT_UPDATE_BY_KEY = select_from(
    _UPDATE_COLUMNS, "inventory_update", where=("idempotency_key = %s",)
)
_SELECT_UPDATE_BY_EXTERNAL_REF = select_from(
    _UPDATE_COLUMNS, "inventory_update", where=("external_ref = %s",)
)

#: Fixed condition literals for the collection filters (values are parameters).
_UPDATE_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "order_id": "order_id = %s",
    "order_item_id": "order_item_id = %s",
    "inventory_type": "inventory_type = %s",
}
_UPDATE_CONDITION_ORDER: tuple[str, ...] = (
    "state",
    "order_id",
    "order_item_id",
    "inventory_type",
)
#: ORDER BY terms shared by every paged collection (joined inside select_from).
_LIST_ORDER_BY: tuple[str, ...] = ("created_at DESC",)

#: The guarded state transitions (design §3.1) — each is one atomic UPDATE
#: with the expected current state in the WHERE clause (a bound parameter,
#: never interpolated). ``attempts`` is passed explicitly (the caller reads
#: the current count and bumps it — the state guard is the real guard).
_MARK_SENT = (
    "UPDATE inventory_update SET state = 'sent', external_ref = %s, "
    "sent_at = %s, confirm_by = %s, attempts = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_CONFIRM_FROM_ACCEPTED = (
    "UPDATE inventory_update SET state = 'confirmed', confirmation_id = %s, "
    "confirmed_at = %s, confirm_by = NULL, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
#: The confirmation variants that also persist the SoT's external reference
#: (REV-IS-3): the inline sync-completed path (and the operator retry of a
#: never-established instruction) confirms an instruction whose external_ref
#: is still NULL — the confirm UPDATE stamps it so the instruction can be
#: polled/correlated by the SoT item id and the state-change events carry it.
_CONFIRM_FROM_ACCEPTED_WITH_REF = (
    "UPDATE inventory_update SET state = 'confirmed', confirmation_id = %s, "
    "confirmed_at = %s, confirm_by = NULL, external_ref = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_CONFIRM_FROM_SENT = (
    "UPDATE inventory_update SET state = 'confirmed', confirmation_id = %s, "
    "confirmed_at = %s, confirm_by = NULL, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_CONFIRM_FROM_SENT_WITH_REF = (
    "UPDATE inventory_update SET state = 'confirmed', confirmation_id = %s, "
    "confirmed_at = %s, confirm_by = NULL, external_ref = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_MARK_FAILED = (
    "UPDATE inventory_update SET state = 'failed', last_error = %s, "
    "confirm_by = NULL, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_CANCEL_ACCEPTED = (
    "UPDATE inventory_update SET state = 'cancelled', cancelled_at = %s, "
    "confirm_by = NULL, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_RETRY_FAILED_TO_SENT = (
    "UPDATE inventory_update SET state = 'sent', attempts = %s, sent_at = %s, "
    "confirm_by = %s, last_error = NULL, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_RECORD_RETRYABLE_FAILURE = (
    "UPDATE inventory_update SET attempts = %s, confirm_by = %s, "
    "last_error = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_EXTEND_DEADLINE = (
    "UPDATE inventory_update SET attempts = %s, confirm_by = %s, "
    "updated_at = now() "
    "WHERE id = %s AND state = %s"
)

#: The sweeper's bounded-page scan (design §7). ``select_from`` composes the
#: validated SELECT/WHERE/ORDER BY; the LIMIT-only tail stays a fixed literal
#: because ``limit_offset=True`` emits ``LIMIT %s OFFSET %s`` and this scan
#: has no OFFSET (design §E.1(b)).
_SELECT_DUE = (
    select_from(
        _UPDATE_COLUMNS,
        "inventory_update",
        where=("state = ANY(%s)", "confirm_by < %s"),
        order_by=("confirm_by",),
    )
    + " LIMIT %s"
)

_PROJECTION_COLUMNS: tuple[str, ...] = (
    "id",
    "order_id",
    "order_item_id",
    "site_id",
    "inventory_type",
    "state",
    "last_confirmed_at",
    "in_flight_update_id",
    "created_at",
    "updated_at",
)
_INSERT_PROJECTION = (
    "INSERT INTO inventory_projection "
    "(id, order_id, order_item_id, site_id, inventory_type, state, "
    "in_flight_update_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_PROJECTION_BY_ID = select_from(
    _PROJECTION_COLUMNS, "inventory_projection", where=("id = %s",)
)
_SELECT_PROJECTION_BY_GRAIN = select_from(
    _PROJECTION_COLUMNS,
    "inventory_projection",
    where=(
        "order_id = %s",
        "order_item_id = %s",
        "site_id = %s",
        "inventory_type = %s",
    ),
)
_UPDATE_PROJECTION_IN_FLIGHT = (
    "UPDATE inventory_projection SET in_flight_update_id = %s, updated_at = now() "
    "WHERE order_id = %s AND order_item_id = %s AND site_id = %s "
    "AND inventory_type = %s"
)
_CONFIRM_PROJECTION = (
    "UPDATE inventory_projection SET state = %s, last_confirmed_at = %s, "
    "in_flight_update_id = NULL, updated_at = now() "
    "WHERE order_id = %s AND order_item_id = %s AND site_id = %s "
    "AND inventory_type = %s"
)
_CLEAR_PROJECTION_IN_FLIGHT = (
    "UPDATE inventory_projection SET in_flight_update_id = NULL, updated_at = now() "
    "WHERE in_flight_update_id = %s"
)
_PROJECTION_CONDITIONS: dict[str, str] = {
    "order_id": "order_id = %s",
    "order_item_id": "order_item_id = %s",
    "site_id": "site_id = %s",
    "inventory_type": "inventory_type = %s",
}
_PROJECTION_CONDITION_ORDER: tuple[str, ...] = (
    "order_id",
    "order_item_id",
    "site_id",
    "inventory_type",
)

_ASSIGNMENT_COLUMNS: tuple[str, ...] = (
    "inventory_type",
    "system_id",
    "updated_at",
    "updated_by",
)
_SELECT_ASSIGNMENT = select_from(
    _ASSIGNMENT_COLUMNS, "inventory_assignment", where=("inventory_type = %s",)
)
_SELECT_ALL_ASSIGNMENTS = select_from(_ASSIGNMENT_COLUMNS, "inventory_assignment")
_REPLACE_ASSIGNMENT = (
    "UPDATE inventory_assignment SET system_id = %s, updated_at = now(), "
    "updated_by = %s WHERE inventory_type = %s"
)

_FALLOUT_COLUMNS: tuple[str, ...] = (
    "id",
    "update_id",
    "order_id",
    "order_item_id",
    "system_id",
    "reason",
    "state",
    "created_at",
    "resolved_at",
    "adoption_entry_id",
    "batch_id",
)
_INSERT_FALLOUT = (
    "INSERT INTO inventory_fallout "
    "(id, update_id, order_id, order_item_id, system_id, reason, state, "
    "adoption_entry_id, batch_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_FALLOUT_BY_ID = select_from(
    _FALLOUT_COLUMNS, "inventory_fallout", where=("id = %s",)
)
_RESOLVE_OPEN_FALLOUT = (
    "UPDATE inventory_fallout SET state = 'resolved', resolved_at = now() "
    "WHERE update_id = %s AND state = 'open'"
)
_FALLOUT_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "order_id": "order_id = %s",
    "order_item_id": "order_item_id = %s",
    "system_id": "system_id = %s",
}
_FALLOUT_CONDITION_ORDER: tuple[str, ...] = (
    "state",
    "order_id",
    "order_item_id",
    "system_id",
)


# --------------------------------------------------------------------------
# Row → dict mapping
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


def _rowcount(result: Any) -> int:
    """``cursor.rowcount`` for the guarded updates (the fake exposes it too)."""
    rowcount = getattr(result, "rowcount", -1)
    return int(rowcount) if isinstance(rowcount, int | float) else -1


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _update_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    payload = row[8] if isinstance(row[8], dict) else {}
    return {
        "id": str(row[0]),
        "idempotency_key": row[1],
        "inventory_type": str(row[2]),
        "action": str(row[3]),
        "order_id": str(row[4]),
        "order_item_id": str(row[5]),
        "site_id": row[6],
        "inventory_item_id": row[7],
        "payload": payload,
        "state": str(row[9]),
        "attempts": int(row[10]),
        "assigned_system_id": str(row[11]),
        "external_ref": row[12],
        "last_error": row[13],
        "confirmation_id": row[14],
        "created_at": _iso(row[15]),
        "updated_at": _iso(row[16]),
        "sent_at": _iso(row[17]),
        "confirmed_at": _iso(row[18]),
        "cancelled_at": _iso(row[19]),
        "confirm_by": _iso(row[20]),
    }


def _projection_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "order_id": str(row[1]),
        "order_item_id": str(row[2]),
        "site_id": row[3],
        "inventory_type": str(row[4]),
        "state": str(row[5]),
        "last_confirmed_at": _iso(row[6]),
        "in_flight_update_id": (str(row[7]) if row[7] is not None else None),
        "created_at": _iso(row[8]),
        "updated_at": _iso(row[9]),
    }


def _assignment_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "inventory_type": str(row[0]),
        "system_id": row[1],
        "updated_at": _iso(row[2]),
        "updated_by": row[3],
    }


def _fallout_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "update_id": (str(row[1]) if row[1] is not None else None),
        "order_id": row[2],
        "order_item_id": (str(row[3]) if row[3] is not None else None),
        "system_id": str(row[4]),
        "reason": str(row[5]),
        "state": str(row[6]),
        "created_at": _iso(row[7]),
        "resolved_at": _iso(row[8]),
        "adoption_entry_id": (str(row[9]) if row[9] is not None else None),
        "batch_id": row[10],
    }


def _where_clauses(
    conditions: dict[str, str],
    order: tuple[str, ...],
    values: dict[str, Any],
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Active condition literals (in ``order``) and their bound parameters.

    The fragments are the fixed ``"column = %s"`` literals from ``conditions``;
    joining them with ``AND`` happens inside ``count_from`` / ``select_from``
    (design §E.1(b), ADR-0033).
    """
    keys = [key for key in order if values.get(key) is not None]
    clauses = tuple(conditions[key] for key in keys)
    params: tuple[Any, ...] = tuple(values[key] for key in keys)
    return clauses, params


# --------------------------------------------------------------------------
# inventory_update — reads
# --------------------------------------------------------------------------


def insert_update(
    conn: Executor,
    *,
    idempotency_key: str,
    inventory_type: str,
    action: str,
    order_id: str,
    order_item_id: str,
    site_id: str | None,
    inventory_item_id: str | None,
    payload: dict[str, Any],
    assigned_system_id: str,
    confirm_by: datetime,
) -> str:
    """Insert an instruction in state ``accepted``; return its id.

    A ``UNIQUE(idempotency_key)`` violation (the cross-entry collision, D3)
    raises ``psycopg.errors.UniqueViolation`` — **non-retryable by design**:
    the caller rolls back, loads the original and returns the original result.
    The outbox row of the losing transaction rolls back with it (no second
    event).
    """
    update_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_UPDATE,
        (
            update_id,
            idempotency_key,
            inventory_type,
            action,
            order_id,
            order_item_id,
            site_id,
            inventory_item_id,
            json.dumps(payload),
            "accepted",
            0,
            assigned_system_id,
            confirm_by,
        ),
    )
    return update_id


def load_update(conn: Executor, update_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_UPDATE_BY_ID, (update_id,)))
    return _update_from_row(rows[0]) if rows else None


def load_update_by_idempotency_key(
    conn: Executor, idempotency_key: str
) -> dict[str, Any] | None:
    """Load the original instruction (the unique-violation resolution)."""
    rows = _rows_of(conn.execute(_SELECT_UPDATE_BY_KEY, (idempotency_key,)))
    return _update_from_row(rows[0]) if rows else None


def load_update_by_external_ref(
    conn: Executor, external_ref: str
) -> dict[str, Any] | None:
    """Load the instruction a callback/poll confirmation correlates to."""
    rows = _rows_of(conn.execute(_SELECT_UPDATE_BY_EXTERNAL_REF, (external_ref,)))
    return _update_from_row(rows[0]) if rows else None


def list_updates(
    conn: Executor,
    *,
    state: str | None,
    order_id: str | None,
    order_item_id: str | None,
    inventory_type: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection (newest first) plus the total count.

    The filters use fixed condition literals (values are parameters — T-7);
    ``fields=`` is **not** applied here — it is a post-query projection in
    the handler and never reaches the SQL text.
    """
    clauses, params = _where_clauses(
        _UPDATE_CONDITIONS,
        _UPDATE_CONDITION_ORDER,
        {
            "state": state,
            "order_id": order_id,
            "order_item_id": order_item_id,
            "inventory_type": inventory_type,
        },
    )
    count_rows = _rows_of(
        conn.execute(count_from("inventory_update", where=clauses), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _UPDATE_COLUMNS,
                "inventory_update",
                where=clauses,
                order_by=_LIST_ORDER_BY,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_update_from_row(row) for row in rows]


def list_due(conn: Executor, *, now: datetime, batch: int) -> list[dict[str, Any]]:
    """The sweeper's bounded page (design §7): instructions whose single
    reconciliation deadline has passed, oldest deadline first."""
    rows = _rows_of(
        conn.execute(
            _SELECT_DUE,
            (["accepted", "sent"], now, batch),
        )
    )
    return [_update_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# inventory_update — guarded transitions (design §3.1)
# --------------------------------------------------------------------------


def mark_sent(
    conn: Executor,
    update_id: str,
    *,
    external_ref: str,
    sent_at: datetime,
    confirm_by: datetime,
    attempts: int,
) -> bool:
    """Guarded ``accepted → sent`` (the dispatch established). False when the
    row is no longer ``accepted`` (a lost race — the caller re-reads)."""
    result = conn.execute(
        _MARK_SENT,
        (external_ref, sent_at, confirm_by, attempts, update_id, "accepted"),
    )
    return _rowcount(result) == 1


def confirm_from_accepted(
    conn: Executor,
    update_id: str,
    *,
    confirmation_id: str,
    confirmed_at: datetime,
    external_ref: str | None = None,
) -> bool:
    """Guarded ``accepted → confirmed`` (the inline dispatch completed
    synchronously). False on a lost race. ``external_ref`` (the SoT's item
    id) is stamped when given — the inline path confirms an instruction
    whose external reference was never established (REV-IS-3)."""
    if external_ref is not None:
        result = conn.execute(
            _CONFIRM_FROM_ACCEPTED_WITH_REF,
            (confirmation_id, confirmed_at, external_ref, update_id, "accepted"),
        )
    else:
        result = conn.execute(
            _CONFIRM_FROM_ACCEPTED,
            (confirmation_id, confirmed_at, update_id, "accepted"),
        )
    return _rowcount(result) == 1


def confirm_from_sent(
    conn: Executor,
    update_id: str,
    *,
    confirmation_id: str,
    confirmed_at: datetime,
    external_ref: str | None = None,
) -> bool:
    """Guarded ``sent → confirmed`` (the callback/sync/poll confirmation).
    False on a lost race — the caller re-reads: already ``confirmed`` →
    no-op; ``cancelled`` → divergence recorded (TM-IS-02). ``external_ref``
    is stamped when given (the retry-of-a-never-established-instruction
    path confirms a row whose external reference is still NULL — REV-IS-3;
    on the callback/poll paths it equals the stored value, a no-op)."""
    if external_ref is not None:
        result = conn.execute(
            _CONFIRM_FROM_SENT_WITH_REF,
            (confirmation_id, confirmed_at, external_ref, update_id, "sent"),
        )
    else:
        result = conn.execute(
            _CONFIRM_FROM_SENT,
            (confirmation_id, confirmed_at, update_id, "sent"),
        )
    return _rowcount(result) == 1


def mark_failed(
    conn: Executor, update_id: str, *, last_error: str, expected_state: str
) -> bool:
    """Guarded ``accepted|sent → failed`` (the retry policy exhausted or a
    non-retryable rejection). False on a lost race."""
    result = conn.execute(_MARK_FAILED, (last_error, update_id, expected_state))
    return _rowcount(result) == 1


def cancel_accepted(conn: Executor, update_id: str, *, cancelled_at: datetime) -> bool:
    """Guarded ``accepted → cancelled`` (PONR = dispatch). False when the
    instruction is past dispatch — the caller reports 409
    ``PastPointOfNoReturn``."""
    result = conn.execute(_CANCEL_ACCEPTED, (cancelled_at, update_id, "accepted"))
    return _rowcount(result) == 1


def retry_failed_to_sent(
    conn: Executor, update_id: str, *, sent_at: datetime, confirm_by: datetime
) -> bool:
    """Guarded ``failed → sent`` (the operator retry re-enters the lifecycle;
    attempts reset — the dispatch attempt increments it). False when the
    instruction is not ``failed`` — the caller reports 409 ``StateConflict``."""
    result = conn.execute(
        _RETRY_FAILED_TO_SENT, (0, sent_at, confirm_by, update_id, "failed")
    )
    return _rowcount(result) == 1


def record_retryable_failure(
    conn: Executor,
    update_id: str,
    *,
    attempts: int,
    confirm_by: datetime,
    last_error: str,
    expected_state: str,
) -> bool:
    """Record a retryable dispatch failure: the instruction **stays** in its
    current state (``accepted`` — not yet sent, still cancellable; or
    ``sent`` — awaiting the sweeper's next attempt) with the bumped attempt
    count and the next reconciliation deadline."""
    result = conn.execute(
        _RECORD_RETRYABLE_FAILURE,
        (attempts, confirm_by, last_error, update_id, expected_state),
    )
    return _rowcount(result) == 1


def extend_deadline(
    conn: Executor,
    update_id: str,
    *,
    attempts: int,
    confirm_by: datetime,
    expected_state: str,
) -> bool:
    """Record a re-dispatch that re-established the wait (a ``sent``
    instruction re-dispatched with the same key): bump the attempt count and
    extend the deadline. Guarded on the expected state."""
    result = conn.execute(
        _EXTEND_DEADLINE, (attempts, confirm_by, update_id, expected_state)
    )
    return _rowcount(result) == 1


# --------------------------------------------------------------------------
# inventory_projection (design §2 — written only by the accept and
# confirmation transactions)
# --------------------------------------------------------------------------


def upsert_projection_pending(
    conn: Executor,
    *,
    order_id: str,
    order_item_id: str,
    site_id: str,
    inventory_type: str,
    in_flight_update_id: str,
) -> str:
    """Create-or-touch the projection entry for the grain at submission:
    state ``pending``, the in-flight reference set. Returns the entry id."""
    rows = _rows_of(
        conn.execute(
            _SELECT_PROJECTION_BY_GRAIN,
            (order_id, order_item_id, site_id, inventory_type),
        )
    )
    if rows:
        entry_id = str(rows[0][0])
        conn.execute(
            _UPDATE_PROJECTION_IN_FLIGHT,
            (in_flight_update_id, order_id, order_item_id, site_id, inventory_type),
        )
        return entry_id
    entry_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_PROJECTION,
        (
            entry_id,
            order_id,
            order_item_id,
            site_id,
            inventory_type,
            "pending",
            in_flight_update_id,
        ),
    )
    return entry_id


def confirm_projection(
    conn: Executor,
    *,
    order_id: str,
    order_item_id: str,
    site_id: str,
    inventory_type: str,
    state: str,
    last_confirmed_at: datetime,
) -> None:
    """The confirmation transaction's projection update: the confirmed state
    (``active``/``terminated``), the confirmation timestamp, the in-flight
    reference cleared — atomically with the instruction transition (D7)."""
    conn.execute(
        _CONFIRM_PROJECTION,
        (state, last_confirmed_at, order_id, order_item_id, site_id, inventory_type),
    )


def clear_projection_in_flight(conn: Executor, in_flight_update_id: str) -> None:
    """Clear the in-flight reference on failure/cancellation (the confirmed
    state is never changed — the spec's "failed update does not change the
    projection")."""
    conn.execute(_CLEAR_PROJECTION_IN_FLIGHT, (in_flight_update_id,))


def load_projection(conn: Executor, entry_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_PROJECTION_BY_ID, (entry_id,)))
    return _projection_from_row(rows[0]) if rows else None


def load_projection_by_grain(
    conn: Executor,
    *,
    order_id: str,
    order_item_id: str,
    site_id: str,
    inventory_type: str,
) -> dict[str, Any] | None:
    rows = _rows_of(
        conn.execute(
            _SELECT_PROJECTION_BY_GRAIN,
            (order_id, order_item_id, site_id, inventory_type),
        )
    )
    return _projection_from_row(rows[0]) if rows else None


def list_projections(
    conn: Executor,
    *,
    order_id: str | None,
    order_item_id: str | None,
    site_id: str | None,
    inventory_type: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    clauses, params = _where_clauses(
        _PROJECTION_CONDITIONS,
        _PROJECTION_CONDITION_ORDER,
        {
            "order_id": order_id,
            "order_item_id": order_item_id,
            "site_id": site_id,
            "inventory_type": inventory_type,
        },
    )
    count_rows = _rows_of(
        conn.execute(count_from("inventory_projection", where=clauses), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _PROJECTION_COLUMNS,
                "inventory_projection",
                where=clauses,
                order_by=_LIST_ORDER_BY,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_projection_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# inventory_assignment (design §2 — the type → registry-entry mapping)
# --------------------------------------------------------------------------


def load_assignment(conn: Executor, inventory_type: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_ASSIGNMENT, (inventory_type,)))
    return _assignment_from_row(rows[0]) if rows else None


def list_assignments(conn: Executor) -> list[dict[str, Any]]:
    rows = _rows_of(conn.execute(_SELECT_ALL_ASSIGNMENTS))
    return [_assignment_from_row(row) for row in rows]


def replace_assignment(
    conn: Executor, *, inventory_type: str, system_id: str, updated_by: str | None
) -> None:
    """Full replace (the ``PUT`` semantics); the caller validated the type and
    the Cedar decision."""
    conn.execute(_REPLACE_ASSIGNMENT, (system_id, updated_by, inventory_type))


# --------------------------------------------------------------------------
# inventory_fallout (design §2 — the ops queue)
# --------------------------------------------------------------------------


def insert_fallout(
    conn: Executor,
    *,
    update_id: str | None,
    order_id: str | None,
    order_item_id: str | None,
    system_id: str,
    reason: str,
    adoption_entry_id: str | None = None,
    batch_id: str | None = None,
) -> str:
    """Record one fallout item (state ``open``); return its id. An item names
    EITHER an instruction (``update_id``) OR an adoption entry
    (``adoption_entry_id`` + ``batch_id``) — the origin grain CHECK pins it
    (design › Data model, additive)."""
    fallout_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_FALLOUT,
        (
            fallout_id,
            update_id,
            order_id,
            order_item_id,
            system_id,
            reason,
            "open",
            adoption_entry_id,
            batch_id,
        ),
    )
    return fallout_id


def resolve_open_fallout(conn: Executor, update_id: str) -> bool:
    """Resolve the instruction's open fallout item (the operator-retry
    confirmation, same transaction as the projection update)."""
    result = conn.execute(_RESOLVE_OPEN_FALLOUT, (update_id,))
    return _rowcount(result) == 1


def load_fallout(conn: Executor, fallout_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_FALLOUT_BY_ID, (fallout_id,)))
    return _fallout_from_row(rows[0]) if rows else None


def list_fallout(
    conn: Executor,
    *,
    state: str | None,
    order_id: str | None,
    order_item_id: str | None,
    system_id: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    clauses, params = _where_clauses(
        _FALLOUT_CONDITIONS,
        _FALLOUT_CONDITION_ORDER,
        {
            "state": state,
            "order_id": order_id,
            "order_item_id": order_item_id,
            "system_id": system_id,
        },
    )
    count_rows = _rows_of(
        conn.execute(count_from("inventory_fallout", where=clauses), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _FALLOUT_COLUMNS,
                "inventory_fallout",
                where=clauses,
                order_by=_LIST_ORDER_BY,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_fallout_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# adoption_batch / adoption_entry (add-installed-base-read-and-adopt —
# design › Data model). Same conventions as above: fixed statement literals,
# values are always parameters, guarded transitions check ``rowcount``.
# --------------------------------------------------------------------------

_BATCH_COLUMNS: tuple[str, ...] = (
    "id",
    "idempotency_key",
    "state",
    "entry_count",
    "adopted_count",
    "rejected_count",
    "failed_count",
    "dispatched_at",
    "cancelled_at",
    "created_at",
    "updated_at",
)
_INSERT_BATCH = (
    "INSERT INTO adoption_batch "
    "(id, idempotency_key, state, entry_count, adopted_count, rejected_count, "
    "failed_count) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_BATCH_BY_ID = select_from(_BATCH_COLUMNS, "adoption_batch", where=("id = %s",))
_SELECT_BATCH_BY_KEY = select_from(
    _BATCH_COLUMNS, "adoption_batch", where=("idempotency_key = %s",)
)
_BATCH_CONDITIONS: dict[str, str] = {"state": "state = %s"}
_BATCH_CONDITION_ORDER: tuple[str, ...] = ("state",)

#: The guarded batch transitions (each one atomic UPDATE with the expected
#: current state in the WHERE clause).
_MARK_BATCH_IN_PROGRESS = (
    "UPDATE adoption_batch SET state = 'inProgress', updated_at = now() "
    "WHERE id = %s AND state = 'accepted'"
)
_REENTER_BATCH_IN_PROGRESS = (
    "UPDATE adoption_batch SET state = 'inProgress', updated_at = now() "
    "WHERE id = %s AND state = ANY(%s)"
)
_CANCEL_BATCH = (
    "UPDATE adoption_batch SET state = 'cancelled', cancelled_at = %s, "
    "updated_at = now() WHERE id = %s AND state = 'accepted'"
)
_ROLLUP_BATCH = (
    "UPDATE adoption_batch SET state = %s, adopted_count = %s, "
    "rejected_count = %s, failed_count = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
#: The PONR stamp — first dispatch only (``dispatched_at IS NULL``).
_STAMP_BATCH_DISPATCHED = (
    "UPDATE adoption_batch SET dispatched_at = %s, updated_at = now() "
    "WHERE id = %s AND dispatched_at IS NULL"
)

_ENTRY_COLUMNS: tuple[str, ...] = (
    "id",
    "batch_id",
    "entry_index",
    "idempotency_key",
    "inventory_type",
    "customer_id",
    "site_id",
    "inventory_item_id",
    "payload",
    "state",
    "attempts",
    "assigned_system_id",
    "external_ref",
    "last_error",
    "confirmation_id",
    "created_at",
    "updated_at",
    "dispatched_at",
    "confirmed_at",
    "confirm_by",
)
_INSERT_ENTRY = (
    "INSERT INTO adoption_entry "
    "(id, batch_id, entry_index, idempotency_key, inventory_type, customer_id, "
    "site_id, inventory_item_id, payload, state, attempts, assigned_system_id, "
    "last_error, confirm_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_ENTRY_BY_ID = select_from(_ENTRY_COLUMNS, "adoption_entry", where=("id = %s",))
_SELECT_ENTRY_BY_KEY = select_from(
    _ENTRY_COLUMNS, "adoption_entry", where=("idempotency_key = %s",)
)
_SELECT_ENTRY_BY_EXTERNAL_REF = select_from(
    _ENTRY_COLUMNS,
    "adoption_entry",
    where=("external_ref = %s", "state = 'dispatched'"),
)
_COUNT_ENTRIES = "SELECT COUNT(*) FROM adoption_entry"
_ENTRY_CONDITIONS: dict[str, str] = {
    "batch_id": "batch_id = %s",
    "state": "state = %s",
    "inventory_type": "inventory_type = %s",
}
_ENTRY_CONDITION_ORDER: tuple[str, ...] = ("batch_id", "state", "inventory_type")

#: The guarded entry transitions (design › Adoption lifecycle).
_MARK_ENTRY_DISPATCHED = (
    "UPDATE adoption_entry SET state = 'dispatched', external_ref = %s, "
    "dispatched_at = %s, confirm_by = %s, attempts = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_MARK_ENTRY_ADOPTED = (
    "UPDATE adoption_entry SET state = 'adopted', confirmation_id = %s, "
    "confirmed_at = %s, confirm_by = NULL, external_ref = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_MARK_ENTRY_FAILED = (
    "UPDATE adoption_entry SET state = 'failed', last_error = %s, "
    "confirm_by = NULL, updated_at = now() WHERE id = %s AND state = %s"
)
_RECORD_ENTRY_RETRYABLE = (
    "UPDATE adoption_entry SET attempts = %s, confirm_by = %s, "
    "last_error = %s, updated_at = now() WHERE id = %s AND state = %s"
)
#: The operator-retry re-entry: ``failed → pending`` with the SAME per-entry
#: key (attempts continue; ``confirm_by`` reset — the dispatch is immediate).
_REQUEUE_ENTRY = (
    "UPDATE adoption_entry SET state = 'pending', confirm_by = %s, "
    "updated_at = now() WHERE id = %s AND state = 'failed'"
)
#: The due-entry scan (RC-IB-1): the batch-state filter is **in the query**
#: (the design's SQL joins ``adoption_batch`` and filters ``b.state =
#: 'inProgress'``) — entries of cancelled/rolled-up batches stay ``pending``
#: with a past ``confirm_by`` forever; without this filter they permanently
#: fill the bounded page and starve reconciliation of every live batch.
_SELECT_DUE_ENTRIES = (
    "SELECT e.id, e.batch_id, e.entry_index, e.idempotency_key, e.inventory_type, "
    "e.customer_id, e.site_id, e.inventory_item_id, e.payload, e.state, "
    "e.attempts, e.assigned_system_id, e.external_ref, e.last_error, "
    "e.confirmation_id, e.created_at, e.updated_at, e.dispatched_at, "
    "e.confirmed_at, e.confirm_by "
    "FROM adoption_entry e JOIN adoption_batch b ON e.batch_id = b.id "
    "WHERE b.state = 'inProgress' AND e.state = ANY(%s) AND e.confirm_by < %s "
    "ORDER BY e.confirm_by LIMIT %s"
)
#: The rollup scan's bounded page of ``inProgress`` batches (LIMIT-only tail
#: fixed literal — ``limit_offset=True`` would add an OFFSET).
_SELECT_IN_PROGRESS_BATCHES = (
    select_from(
        _BATCH_COLUMNS,
        "adoption_batch",
        where=("state = 'inProgress'",),
        order_by=("created_at",),
    )
    + " LIMIT %s"
)
#: The stuck-``accepted`` recovery scan (RC-IB-4): a batch whose dispatch-gate
#: transaction failed (OCC exhaustion / transient DSQL error) stays ``accepted``
#: with undispatchable ``pending`` entries — both other scans require
#: ``inProgress``, so nothing else ever recovers it. The sweeper lists the
#: ``accepted`` batches and recovers the ones whose entries' grace period
#: (``confirm_by``) has passed.
_SELECT_ACCEPTED_BATCHES = (
    select_from(
        _BATCH_COLUMNS,
        "adoption_batch",
        where=("state = 'accepted'",),
        order_by=("created_at",),
    )
    + " LIMIT %s"
)
_RESOLVE_OPEN_FALLOUT_FOR_ENTRY = (
    "UPDATE inventory_fallout SET state = 'resolved', resolved_at = now() "
    "WHERE adoption_entry_id = %s AND state = 'open'"
)
_INSERT_ADOPTION_PROJECTION = (
    "INSERT INTO inventory_projection "
    "(id, order_id, order_item_id, site_id, inventory_type, state, "
    "last_confirmed_at, adoption_batch_id, adoption_entry_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


def _batch_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "idempotency_key": row[1],
        "state": str(row[2]),
        "entry_count": int(row[3]),
        "adopted_count": int(row[4]),
        "rejected_count": int(row[5]),
        "failed_count": int(row[6]),
        "dispatched_at": _iso(row[7]),
        "cancelled_at": _iso(row[8]),
        "created_at": _iso(row[9]),
        "updated_at": _iso(row[10]),
    }


def _entry_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    payload = row[8] if isinstance(row[8], dict) else {}
    return {
        "id": str(row[0]),
        "batch_id": str(row[1]),
        "entry_index": int(row[2]),
        "idempotency_key": row[3],
        "inventory_type": str(row[4]),
        "customer_id": str(row[5]),
        "site_id": row[6],
        "inventory_item_id": row[7],
        "payload": payload,
        "state": str(row[9]),
        "attempts": int(row[10]),
        "assigned_system_id": row[11],
        "external_ref": row[12],
        "last_error": row[13],
        "confirmation_id": row[14],
        "created_at": _iso(row[15]),
        "updated_at": _iso(row[16]),
        "dispatched_at": _iso(row[17]),
        "confirmed_at": _iso(row[18]),
        "confirm_by": _iso(row[19]),
    }


# -- adoption_batch ---------------------------------------------------------


def insert_adoption_batch(
    conn: Executor,
    *,
    idempotency_key: str,
    entry_count: int,
    rejected_count: int,
) -> str:
    """Insert an adoption batch in state ``accepted``; return its id.

    A ``UNIQUE(idempotency_key)`` violation (the cross-entry, cross-principal
    resubmission guard) raises ``psycopg.errors.UniqueViolation`` —
    **non-retryable by design**: the caller rolls back, loads the original and
    returns the original result (the delivered ``insert_update`` pattern)."""
    batch_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_BATCH,
        (batch_id, idempotency_key, "accepted", entry_count, 0, rejected_count, 0),
    )
    return batch_id


def load_adoption_batch(conn: Executor, batch_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_BATCH_BY_ID, (batch_id,)))
    return _batch_from_row(rows[0]) if rows else None


def load_adoption_batch_by_idempotency_key(
    conn: Executor, idempotency_key: str
) -> dict[str, Any] | None:
    """Load the original batch (the unique-violation resolution)."""
    rows = _rows_of(conn.execute(_SELECT_BATCH_BY_KEY, (idempotency_key,)))
    return _batch_from_row(rows[0]) if rows else None


def list_adoption_batches(
    conn: Executor,
    *,
    state: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the batch collection (newest first) plus the total count."""
    clauses, params = _where_clauses(
        _BATCH_CONDITIONS, _BATCH_CONDITION_ORDER, {"state": state}
    )
    count_rows = _rows_of(
        conn.execute(count_from("adoption_batch", where=clauses), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _BATCH_COLUMNS,
                "adoption_batch",
                where=clauses,
                order_by=_LIST_ORDER_BY,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_batch_from_row(row) for row in rows]


def mark_adoption_batch_in_progress(conn: Executor, batch_id: str) -> bool:
    """Guarded ``accepted → inProgress`` (the dispatch gate). False on a lost
    race (e.g. a concurrent cancel) — the caller re-reads."""
    result = conn.execute(_MARK_BATCH_IN_PROGRESS, (batch_id,))
    return _rowcount(result) == 1


def reenter_adoption_batch_in_progress(
    conn: Executor, batch_id: str, *, expected_states: tuple[str, ...]
) -> bool:
    """Guarded ``partial|failed → inProgress`` (the operator retry re-entry)."""
    result = conn.execute(_REENTER_BATCH_IN_PROGRESS, (batch_id, list(expected_states)))
    return _rowcount(result) == 1


def cancel_adoption_batch(
    conn: Executor, batch_id: str, *, cancelled_at: datetime
) -> bool:
    """Guarded ``accepted → cancelled`` (PONR = the first entry dispatched).
    False when the batch is past dispatch — the caller reports 409."""
    result = conn.execute(_CANCEL_BATCH, (cancelled_at, batch_id))
    return _rowcount(result) == 1


def rollup_adoption_batch(
    conn: Executor,
    batch_id: str,
    *,
    target_state: str,
    adopted_count: int,
    rejected_count: int,
    failed_count: int,
    expected_state: str,
) -> bool:
    """The guarded rollup write: the target state + the recomputed counts in
    one atomic UPDATE (``WHERE id AND state = expected`` — a lost race is a
    clean no-op; the outbox row commits with it or not at all)."""
    result = conn.execute(
        _ROLLUP_BATCH,
        (
            target_state,
            adopted_count,
            rejected_count,
            failed_count,
            batch_id,
            expected_state,
        ),
    )
    return _rowcount(result) == 1


def stamp_adoption_batch_dispatched(
    conn: Executor, batch_id: str, *, dispatched_at: datetime
) -> bool:
    """The PONR stamp — the batch's ``dispatched_at`` is set on the first
    entry dispatch, **first time only** (``WHERE dispatched_at IS NULL``)."""
    result = conn.execute(_STAMP_BATCH_DISPATCHED, (dispatched_at, batch_id))
    return _rowcount(result) == 1


# -- adoption_entry ---------------------------------------------------------


def insert_adoption_entry(
    conn: Executor,
    *,
    batch_id: str,
    entry_index: int,
    idempotency_key: str,
    inventory_type: str,
    customer_id: str,
    site_id: str | None,
    inventory_item_id: str | None,
    payload: dict[str, Any],
    state: str,
    assigned_system_id: str | None,
    last_error: str | None,
    confirm_by: datetime | None,
) -> str:
    """Insert one adoption entry; return its id. ``state`` is ``pending``
    (dispatchable) or ``rejected`` (terminal, invalid input / unassigned type,
    with the reason in ``last_error``)."""
    entry_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ENTRY,
        (
            entry_id,
            batch_id,
            entry_index,
            idempotency_key,
            inventory_type,
            customer_id,
            site_id,
            inventory_item_id,
            json.dumps(payload),
            state,
            0,
            assigned_system_id,
            last_error,
            confirm_by,
        ),
    )
    return entry_id


def load_adoption_entry(conn: Executor, entry_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_ENTRY_BY_ID, (entry_id,)))
    return _entry_from_row(rows[0]) if rows else None


def load_adoption_entry_by_idempotency_key(
    conn: Executor, idempotency_key: str
) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_ENTRY_BY_KEY, (idempotency_key,)))
    return _entry_from_row(rows[0]) if rows else None


def load_adoption_entry_by_external_ref(
    conn: Executor, external_ref: str
) -> dict[str, Any] | None:
    """Load the dispatched entry a callback/poll confirmation correlates to."""
    rows = _rows_of(conn.execute(_SELECT_ENTRY_BY_EXTERNAL_REF, (external_ref,)))
    return _entry_from_row(rows[0]) if rows else None


def list_adoption_entries(
    conn: Executor,
    *,
    batch_id: str | None,
    result: str | None,
    inventory_type: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    clauses, params = _where_clauses(
        _ENTRY_CONDITIONS,
        _ENTRY_CONDITION_ORDER,
        {"batch_id": batch_id, "state": result, "inventory_type": inventory_type},
    )
    count_rows = _rows_of(
        conn.execute(count_from("adoption_entry", where=clauses), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _ENTRY_COLUMNS,
                "adoption_entry",
                where=clauses,
                order_by=_LIST_ORDER_BY,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_entry_from_row(row) for row in rows]


def list_adoption_entries_for_batch(
    conn: Executor, batch_id: str
) -> list[dict[str, Any]]:
    """All entries of one batch (the rollup's input; bounded by the batch
    ceiling)."""
    rows = _rows_of(
        conn.execute(
            select_from(_ENTRY_COLUMNS, "adoption_entry", where=("batch_id = %s",)),
            (batch_id,),
        )
    )
    return [_entry_from_row(row) for row in rows]


def count_adoption_entries(conn: Executor, batch_id: str, *, state: str) -> int:
    """One state's entry count for the batch (the rollup recomputes from
    fresh states — no GROUP BY needed at demo scale)."""
    rows = _rows_of(
        conn.execute(
            _COUNT_ENTRIES + " WHERE batch_id = %s AND state = %s",
            (batch_id, state),
        )
    )
    return int(rows[0][0]) if rows else 0


def list_due_adoption_entries(
    conn: Executor, *, now: datetime, batch: int
) -> list[dict[str, Any]]:
    """The sweeper's bounded due-entry page: entries whose reconciliation
    deadline has passed, oldest deadline first, **only entries of
    ``inProgress`` batches** (the batch-state filter is in the query — RC-IB-1:
    cancelled-batch entries stay permanently due and must never occupy the
    page). The caller re-checks the batch state per entry as a race guard.
    """
    rows = _rows_of(
        conn.execute(
            _SELECT_DUE_ENTRIES,
            (["pending", "dispatched"], now, batch),
        )
    )
    return [_entry_from_row(row) for row in rows]


def list_in_progress_adoption_batches(
    conn: Executor, *, batch: int
) -> list[dict[str, Any]]:
    """The rollup scan's bounded page of ``inProgress`` batches."""
    rows = _rows_of(conn.execute(_SELECT_IN_PROGRESS_BATCHES, (batch,)))
    return [_batch_from_row(row) for row in rows]


def list_accepted_adoption_batches(
    conn: Executor, *, batch: int
) -> list[dict[str, Any]]:
    """The stuck-``accepted`` recovery scan's bounded page (RC-IB-4): batches
    still ``accepted`` (the dispatch gate never committed). The caller decides
    per batch whether it is stuck (its entries' grace period has passed)."""
    rows = _rows_of(conn.execute(_SELECT_ACCEPTED_BATCHES, (batch,)))
    return [_batch_from_row(row) for row in rows]


def mark_adoption_entry_dispatched(
    conn: Executor,
    entry_id: str,
    *,
    external_ref: str,
    dispatched_at: datetime,
    confirm_by: datetime,
    attempts: int,
    expected_state: str,
) -> bool:
    """Guarded ``pending → dispatched`` (the dispatch established; the
    external ref + the confirmation deadline are stamped). False on a lost
    race."""
    result = conn.execute(
        _MARK_ENTRY_DISPATCHED,
        (
            external_ref,
            dispatched_at,
            confirm_by,
            attempts,
            entry_id,
            expected_state,
        ),
    )
    return _rowcount(result) == 1


def mark_adoption_entry_adopted(
    conn: Executor,
    entry_id: str,
    *,
    confirmation_id: str,
    confirmed_at: datetime,
    external_ref: str | None,
    expected_state: str,
) -> bool:
    """Guarded ``dispatched → adopted`` (the shared confirmation transition;
    confirmation-id idempotency — a redelivery finds the entry already
    ``adopted`` and is a no-op). ``external_ref`` is stamped when given (the
    inline sync-completed path confirms an entry whose external reference was
    never established)."""
    if external_ref is not None:
        result = conn.execute(
            _MARK_ENTRY_ADOPTED,
            (
                confirmation_id,
                confirmed_at,
                external_ref,
                entry_id,
                expected_state,
            ),
        )
    else:
        result = conn.execute(
            "UPDATE adoption_entry SET state = 'adopted', confirmation_id = %s, "
            "confirmed_at = %s, confirm_by = NULL, updated_at = now() "
            "WHERE id = %s AND state = %s",
            (confirmation_id, confirmed_at, entry_id, expected_state),
        )
    return _rowcount(result) == 1


def mark_adoption_entry_failed(
    conn: Executor,
    entry_id: str,
    *,
    last_error: str,
    expected_state: str,
) -> bool:
    """Guarded ``pending|dispatched → failed`` (the retry policy exhausted or
    a non-retryable rejection). False on a lost race."""
    result = conn.execute(_MARK_ENTRY_FAILED, (last_error, entry_id, expected_state))
    return _rowcount(result) == 1


def record_adoption_entry_retryable_failure(
    conn: Executor,
    entry_id: str,
    *,
    attempts: int,
    confirm_by: datetime,
    last_error: str,
    expected_state: str,
) -> bool:
    """Record a retryable dispatch failure: the entry **stays** in its current
    state with the bumped attempt count and the backoff deadline (the sweeper
    re-dispatches with the same key)."""
    result = conn.execute(
        _RECORD_ENTRY_RETRYABLE,
        (attempts, confirm_by, last_error, entry_id, expected_state),
    )
    return _rowcount(result) == 1


def requeue_adoption_entry(
    conn: Executor, entry_id: str, *, confirm_by: datetime
) -> bool:
    """Guarded ``failed → pending`` (the operator retry re-entry; the SAME
    per-entry key — attempts continue, ``confirm_by`` reset). False when the
    entry is not ``failed``."""
    result = conn.execute(_REQUEUE_ENTRY, (confirm_by, entry_id))
    return _rowcount(result) == 1


def resolve_open_fallout_for_entry(conn: Executor, entry_id: str) -> bool:
    """Resolve the entry's open fallout item (the confirmation after an
    operator retry, same transaction as the adoption transition)."""
    result = conn.execute(_RESOLVE_OPEN_FALLOUT_FOR_ENTRY, (entry_id,))
    return _rowcount(result) == 1


def insert_adoption_projection(
    conn: Executor,
    *,
    inventory_type: str,
    site_id: str,
    adoption_batch_id: str,
    adoption_entry_id: str,
    state: str,
    last_confirmed_at: datetime,
) -> str:
    """Insert the adoption-grain projection row (design D13): the order
    references are NULL; the grain CHECK pins exactly one grain per row.
    At-most-once is guaranteed by the entry-state guard (the row is inserted
    only inside the guarded ``→ adopted`` transition, which runs once per
    entry). Returns the projection entry id."""
    entry_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ADOPTION_PROJECTION,
        (
            entry_id,
            None,
            None,
            site_id,
            inventory_type,
            state,
            last_confirmed_at,
            adoption_batch_id,
            adoption_entry_id,
        ),
    )
    return entry_id
