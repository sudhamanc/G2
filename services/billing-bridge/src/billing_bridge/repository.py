"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`.

Every statement is a fixed literal with ``%s`` placeholders — values are
always parameters, never interpolated into the statement text (AGENTS.md
§8.4; threat-model 7). The ``fields=`` selection is a **post-query projection**
applied in the handler modules — it never reaches the SQL text; the
``state``/``kind``/``orderId``/``orderItemId``/``billingAccountId`` filters and
the ``{id}`` path values are bound parameters.

**Guarded transitions** (design §2/§3.1): every state change is a single
atomic ``UPDATE … SET … WHERE id = %s AND state = <expected>`` and the work
function returns whether a row was affected (``cursor.rowcount``) — the caller
maps a lost race to a clean no-op (already in the target state) or a 409,
never a double projection change or double event.

The ``UNIQUE(idempotency_key)`` violation on insert raises
``psycopg.errors.UniqueViolation`` — **non-retryable by design**: the caller
(``accept.py``) rolls back, loads the original instruction and returns the
original result (the cross-entry guard, D3).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from galaxy_common.db import Executor

__all__ = [
    "cancel_accepted",
    "clear_state_in_flight",
    "confirm_from_sent",
    "confirm_state",
    "extend_deadline",
    "fail_state",
    "insert_fallout",
    "insert_instruction",
    "list_due",
    "list_fallout",
    "list_instructions",
    "list_instructions_by_external_ref",
    "list_states",
    "load_fallout",
    "load_instruction",
    "load_instruction_by_idempotency_key",
    "load_state",
    "load_state_by_grain",
    "mark_failed",
    "mark_outbox_published",
    "mark_sent",
    "record_retryable_failure",
    "resolve_open_fallout",
    "retry_failed_to_sent",
    "upsert_not_billable",
    "upsert_state_pending",
]


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_INSTRUCTION_COLUMNS = (
    "id, idempotency_key, kind, state, order_id, order_item_id, "
    "product_specification_id, billing_account_id, charge_start_date, "
    "system_id, external_charge_ref, attempts, last_error, confirmation_id, "
    "created_at, updated_at, sent_at, confirmed_at, cancelled_at, confirm_by"
)

#: ``state`` is omitted — the DDL default ``'accepted'`` applies (the accept
#: transaction never inserts any other state). ``system_id`` is the resolved
#: registry entry recorded at submission (D4 — fallout and audit name the
#: target even if the registry changes later); ``external_charge_ref`` is the
#: charge-stop's resolved charge reference (charge-start leaves it NULL until
#: dispatch/confirmation).
_INSERT_INSTRUCTION = (
    "INSERT INTO billing_instruction "
    "(id, idempotency_key, kind, order_id, order_item_id, "
    "product_specification_id, billing_account_id, charge_start_date, "
    "system_id, external_charge_ref, confirm_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_SELECT_INSTRUCTION_BY_ID = (
    f"SELECT {_INSTRUCTION_COLUMNS} FROM billing_instruction WHERE id = %s"
)
_SELECT_INSTRUCTION_BY_KEY = (
    f"SELECT {_INSTRUCTION_COLUMNS} FROM billing_instruction WHERE idempotency_key = %s"
)
_SELECT_INSTRUCTION_BY_EXTERNAL_REF = (
    f"SELECT {_INSTRUCTION_COLUMNS} FROM billing_instruction "
    "WHERE external_charge_ref = %s ORDER BY created_at ASC"
)

_COUNT_INSTRUCTIONS = "SELECT COUNT(*) FROM billing_instruction"
_SELECT_INSTRUCTIONS_BASE = f"SELECT {_INSTRUCTION_COLUMNS} FROM billing_instruction"
#: Fixed condition literals for the collection filters (values are parameters).
_INSTRUCTION_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "kind": "kind = %s",
    "order_id": "order_id = %s",
    "order_item_id": "order_item_id = %s",
    "billing_account_id": "billing_account_id = %s",
}
_INSTRUCTION_CONDITION_ORDER: tuple[str, ...] = (
    "state",
    "kind",
    "order_id",
    "order_item_id",
    "billing_account_id",
)
_LIST_ORDER_BY = " ORDER BY created_at DESC"
_LIST_LIMIT_OFFSET = " LIMIT %s OFFSET %s"

#: The guarded state transitions (design §3.1) — each is one atomic UPDATE
#: with the expected current state in the WHERE clause (a bound parameter,
#: never interpolated). ``attempts`` is passed explicitly (the caller reads
#: the current count and bumps it — the state guard is the real guard).
#: ``system_id`` is recorded at dispatch (D4) so fallout and audit name the
#: target even if the registry changes later.
_MARK_SENT = (
    "UPDATE billing_instruction SET state = 'sent', external_charge_ref = %s, "
    "system_id = %s, sent_at = %s, confirm_by = %s, attempts = %s, "
    "updated_at = now() WHERE id = %s AND state = %s"
)
_CONFIRM_FROM_SENT = (
    "UPDATE billing_instruction SET state = 'confirmed', confirmation_id = %s, "
    "confirmed_at = %s, confirm_by = NULL, external_charge_ref = %s, "
    "updated_at = now() WHERE id = %s AND state = %s"
)
_MARK_FAILED = (
    "UPDATE billing_instruction SET state = 'failed', last_error = %s, "
    "confirm_by = NULL, updated_at = now() WHERE id = %s AND state = %s"
)
_CANCEL_ACCEPTED = (
    "UPDATE billing_instruction SET state = 'cancelled', cancelled_at = %s, "
    "confirm_by = NULL, updated_at = now() WHERE id = %s AND state = %s"
)
_RETRY_FAILED_TO_SENT = (
    "UPDATE billing_instruction SET state = 'sent', sent_at = %s, "
    "confirm_by = %s, last_error = NULL, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_RECORD_RETRYABLE_FAILURE = (
    "UPDATE billing_instruction SET attempts = %s, confirm_by = %s, "
    "last_error = %s, updated_at = now() WHERE id = %s AND state = %s"
)
_EXTEND_DEADLINE = (
    "UPDATE billing_instruction SET attempts = %s, confirm_by = %s, "
    "updated_at = now() WHERE id = %s AND state = %s"
)
#: The re-dispatch variant that stamps the external charge reference (the
#: operator retry of a failed instruction re-establishes the wait AND records
#: the charge id the billing system accepted).
_EXTEND_DEADLINE_WITH_REF = (
    "UPDATE billing_instruction SET attempts = %s, confirm_by = %s, "
    "external_charge_ref = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)

#: The sweeper's bounded-page scan (design §7).
_SELECT_DUE = (
    f"SELECT {_INSTRUCTION_COLUMNS} FROM billing_instruction "
    "WHERE state = ANY(%s) AND confirm_by <= %s ORDER BY confirm_by LIMIT %s"
)

_STATE_COLUMNS = (
    "id, order_id, order_item_id, billing_account_id, state, "
    "last_transition_at, external_charge_ref, in_flight_instruction_id, "
    "in_flight_instruction_kind, created_at, updated_at"
)
_INSERT_STATE = (
    "INSERT INTO billing_state "
    "(id, order_id, order_item_id, billing_account_id, state, "
    "last_transition_at, in_flight_instruction_id, in_flight_instruction_kind) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_STATE_BY_ID = f"SELECT {_STATE_COLUMNS} FROM billing_state WHERE id = %s"
_SELECT_STATE_BY_GRAIN = (
    f"SELECT {_STATE_COLUMNS} FROM billing_state "
    "WHERE order_id = %s AND order_item_id = %s"
)
_UPDATE_STATE_IN_FLIGHT = (
    "UPDATE billing_state SET in_flight_instruction_id = %s, "
    "in_flight_instruction_kind = %s, updated_at = now() "
    "WHERE order_id = %s AND order_item_id = %s"
)
_UPSERT_NOT_BILLABLE = (
    "UPDATE billing_state SET state = 'not-billable', "
    "last_transition_at = %s, in_flight_instruction_id = NULL, "
    "in_flight_instruction_kind = NULL, updated_at = now() "
    "WHERE order_id = %s AND order_item_id = %s"
)
_CONFIRM_STATE = (
    "UPDATE billing_state SET state = %s, last_transition_at = %s, "
    "external_charge_ref = %s, in_flight_instruction_id = NULL, "
    "in_flight_instruction_kind = NULL, updated_at = now() "
    "WHERE order_id = %s AND order_item_id = %s"
)
_FAIL_STATE = (
    "UPDATE billing_state SET state = %s, last_transition_at = %s, "
    "in_flight_instruction_id = NULL, in_flight_instruction_kind = NULL, "
    "updated_at = now() WHERE order_id = %s AND order_item_id = %s"
)
_CLEAR_STATE_IN_FLIGHT = (
    "UPDATE billing_state SET in_flight_instruction_id = NULL, "
    "in_flight_instruction_kind = NULL, updated_at = now() "
    "WHERE in_flight_instruction_id = %s"
)
_COUNT_STATES = "SELECT COUNT(*) FROM billing_state"
_SELECT_STATES_BASE = f"SELECT {_STATE_COLUMNS} FROM billing_state"
_STATE_CONDITIONS: dict[str, str] = {
    "order_id": "order_id = %s",
    "order_item_id": "order_item_id = %s",
    "billing_account_id": "billing_account_id = %s",
    "state": "state = %s",
}
_STATE_CONDITION_ORDER: tuple[str, ...] = (
    "order_id",
    "order_item_id",
    "billing_account_id",
    "state",
)
#: The billing-state collection orders by order_item_id (contract ›
#: listBillingState — stable paging).
_STATE_LIST_ORDER_BY = " ORDER BY order_item_id ASC"

_FALLOUT_COLUMNS = (
    "id, instruction_id, order_id, order_item_id, system_id, reason, state, "
    "created_at, resolved_at"
)
_INSERT_FALLOUT = (
    "INSERT INTO billing_fallout "
    "(id, instruction_id, order_id, order_item_id, system_id, reason, state) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_FALLOUT_BY_ID = f"SELECT {_FALLOUT_COLUMNS} FROM billing_fallout WHERE id = %s"
_RESOLVE_OPEN_FALLOUT = (
    "UPDATE billing_fallout SET state = 'resolved', resolved_at = now() "
    "WHERE instruction_id = %s AND state = 'open'"
)
_COUNT_FALLOUT = "SELECT COUNT(*) FROM billing_fallout"
_SELECT_FALLOUT_BASE = f"SELECT {_FALLOUT_COLUMNS} FROM billing_fallout"
_FALLOUT_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "order_id": "order_id = %s",
    "order_item_id": "order_item_id = %s",
    "instruction_id": "instruction_id = %s",
}
_FALLOUT_CONDITION_ORDER: tuple[str, ...] = (
    "state",
    "order_id",
    "order_item_id",
    "instruction_id",
)

_MARK_OUTBOX_PUBLISHED = (
    "UPDATE billing_bridge_outbox SET published_at = now() "
    "WHERE id = %s AND published_at IS NULL"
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
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


def _instruction_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "idempotency_key": row[1],
        "kind": str(row[2]),
        "state": str(row[3]),
        "order_id": str(row[4]),
        "order_item_id": str(row[5]),
        "product_specification_id": row[6],
        "billing_account_id": str(row[7]),
        "charge_start_date": _iso(row[8]),
        "system_id": row[9],
        "external_charge_ref": row[10],
        "attempts": int(row[11]),
        "last_error": row[12],
        "confirmation_id": row[13],
        "created_at": _iso(row[14]),
        "updated_at": _iso(row[15]),
        "sent_at": _iso(row[16]),
        "confirmed_at": _iso(row[17]),
        "cancelled_at": _iso(row[18]),
        "confirm_by": _iso(row[19]),
    }


def _state_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "order_id": str(row[1]),
        "order_item_id": str(row[2]),
        "billing_account_id": str(row[3]),
        "state": str(row[4]),
        "last_transition_at": _iso(row[5]),
        "external_charge_ref": row[6],
        "in_flight_instruction_id": (str(row[7]) if row[7] is not None else None),
        "in_flight_instruction_kind": row[8],
        "created_at": _iso(row[9]),
        "updated_at": _iso(row[10]),
    }


def _fallout_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "instruction_id": str(row[1]),
        "order_id": str(row[2]),
        "order_item_id": str(row[3]),
        "system_id": str(row[4]),
        "reason": str(row[5]),
        "state": str(row[6]),
        "created_at": _iso(row[7]),
        "resolved_at": _iso(row[8]),
    }


def _where_and_params(
    conditions: dict[str, str],
    order: tuple[str, ...],
    values: dict[str, Any],
) -> tuple[str, tuple[Any, ...]]:
    """Build the AND-joined WHERE clause from the fixed condition literals."""
    active = {key: values[key] for key in order if values.get(key) is not None}
    clauses = [conditions[key] for key in order if key in active]
    params: tuple[Any, ...] = tuple(active[key] for key in order if key in active)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, params


# --------------------------------------------------------------------------
# billing_instruction — reads
# --------------------------------------------------------------------------


def insert_instruction(
    conn: Executor,
    *,
    idempotency_key: str,
    kind: str,
    order_id: str,
    order_item_id: str,
    product_specification_id: str | None,
    billing_account_id: str,
    charge_start_date: date | None,
    system_id: str,
    external_charge_ref: str | None,
    confirm_by: datetime,
) -> str:
    """Insert an instruction in state ``accepted``; return its id.

    A ``UNIQUE(idempotency_key)`` violation (the cross-entry collision, D3)
    raises ``psycopg.errors.UniqueViolation`` — **non-retryable by design**:
    the caller rolls back, loads the original and returns the original result.
    The outbox row of the losing transaction rolls back with it (no second
    event).
    """
    instruction_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_INSTRUCTION,
        (
            instruction_id,
            idempotency_key,
            kind,
            order_id,
            order_item_id,
            product_specification_id,
            billing_account_id,
            charge_start_date,
            system_id,
            external_charge_ref,
            confirm_by,
        ),
    )
    return instruction_id


def load_instruction(conn: Executor, instruction_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_INSTRUCTION_BY_ID, (instruction_id,)))
    return _instruction_from_row(rows[0]) if rows else None


def load_instruction_by_idempotency_key(
    conn: Executor, idempotency_key: str
) -> dict[str, Any] | None:
    """Load the original instruction (the unique-violation resolution)."""
    rows = _rows_of(conn.execute(_SELECT_INSTRUCTION_BY_KEY, (idempotency_key,)))
    return _instruction_from_row(rows[0]) if rows else None


def list_instructions_by_external_ref(
    conn: Executor, external_ref: str
) -> list[dict[str, Any]]:
    """All instructions carrying the external reference, oldest first.

    A charge-start and its charge-stop share the charge's external ref, so
    the callback/poll correlation loads EVERY match and the caller picks by
    state and kind — the row order is never the guard (CR-BB-02)."""
    rows = _rows_of(conn.execute(_SELECT_INSTRUCTION_BY_EXTERNAL_REF, (external_ref,)))
    return [_instruction_from_row(row) for row in rows]


def list_instructions(
    conn: Executor,
    *,
    state: str | None,
    kind: str | None,
    order_id: str | None,
    order_item_id: str | None,
    billing_account_id: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection (newest first) plus the total count.

    The filters use fixed condition literals (values are parameters —
    threat-model 7); ``fields=`` is **not** applied here — it is a post-query
    projection in the handler and never reaches the SQL text.
    """
    where, params = _where_and_params(
        _INSTRUCTION_CONDITIONS,
        _INSTRUCTION_CONDITION_ORDER,
        {
            "state": state,
            "kind": kind,
            "order_id": order_id,
            "order_item_id": order_item_id,
            "billing_account_id": billing_account_id,
        },
    )
    count_rows = _rows_of(conn.execute(_COUNT_INSTRUCTIONS + where, params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_INSTRUCTIONS_BASE + where + _LIST_ORDER_BY + _LIST_LIMIT_OFFSET,
            params + (limit, offset),
        )
    )
    return total, [_instruction_from_row(row) for row in rows]


def list_due(conn: Executor, *, now: datetime, batch: int) -> list[dict[str, Any]]:
    """The sweeper's bounded page (design §7): instructions whose single
    reconciliation deadline has passed, oldest deadline first."""
    rows = _rows_of(
        conn.execute(
            _SELECT_DUE,
            (["accepted", "sent"], now, batch),
        )
    )
    return [_instruction_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# billing_instruction — guarded transitions (design §3.1)
# --------------------------------------------------------------------------


def mark_sent(
    conn: Executor,
    instruction_id: str,
    *,
    external_ref: str,
    system_id: str,
    sent_at: datetime,
    confirm_by: datetime,
    attempts: int,
) -> bool:
    """Guarded ``accepted → sent`` (the dispatch established — the PONR
    moment). ``system_id`` is recorded here (D4). False when the row is no
    longer ``accepted`` (a lost race — the caller re-reads)."""
    result = conn.execute(
        _MARK_SENT,
        (
            external_ref,
            system_id,
            sent_at,
            confirm_by,
            attempts,
            instruction_id,
            "accepted",
        ),
    )
    return _rowcount(result) == 1


def confirm_from_sent(
    conn: Executor,
    instruction_id: str,
    *,
    confirmation_id: str,
    confirmed_at: datetime,
    external_ref: str | None = None,
) -> bool:
    """Guarded ``sent → confirmed`` (the callback/sync/poll confirmation).
    False on a lost race — the caller re-reads: already ``confirmed`` →
    no-op (the redelivered confirmation); otherwise 409. ``external_ref``
    (the billing system's charge id) is stamped when given."""
    if external_ref is not None:
        result = conn.execute(
            _CONFIRM_FROM_SENT,
            (confirmation_id, confirmed_at, external_ref, instruction_id, "sent"),
        )
    else:
        result = conn.execute(
            "UPDATE billing_instruction SET state = 'confirmed', "
            "confirmation_id = %s, confirmed_at = %s, confirm_by = NULL, "
            "updated_at = now() WHERE id = %s AND state = %s",
            (confirmation_id, confirmed_at, instruction_id, "sent"),
        )
    return _rowcount(result) == 1


def mark_failed(
    conn: Executor, instruction_id: str, *, last_error: str, expected_state: str
) -> bool:
    """Guarded ``accepted|sent → failed`` (the retry policy exhausted).
    False on a lost race."""
    result = conn.execute(_MARK_FAILED, (last_error, instruction_id, expected_state))
    return _rowcount(result) == 1


def cancel_accepted(
    conn: Executor, instruction_id: str, *, cancelled_at: datetime
) -> bool:
    """Guarded ``accepted → cancelled`` (PONR = dispatch). False when the
    instruction is past dispatch — the caller reports 409
    ``PastPointOfNoReturn``."""
    result = conn.execute(_CANCEL_ACCEPTED, (cancelled_at, instruction_id, "accepted"))
    return _rowcount(result) == 1


def retry_failed_to_sent(
    conn: Executor, instruction_id: str, *, sent_at: datetime, confirm_by: datetime
) -> bool:
    """Guarded ``failed → sent`` (the operator retry re-enters the lifecycle
    with the **same** idempotency key; the attempt count is NOT reset — the
    contract's retry example reports the continued count). False when the
    instruction is not ``failed`` — the caller reports 409 ``StateConflict``."""
    result = conn.execute(
        _RETRY_FAILED_TO_SENT, (sent_at, confirm_by, instruction_id, "failed")
    )
    return _rowcount(result) == 1


def record_retryable_failure(
    conn: Executor,
    instruction_id: str,
    *,
    attempts: int,
    confirm_by: datetime,
    last_error: str,
    expected_state: str,
) -> bool:
    """Record a retryable dispatch failure: the instruction **stays** in its
    current state (``accepted`` — not yet sent, still cancellable; or
    ``sent`` — awaiting the sweeper's next attempt) with the bumped attempt
    count and the next reconciliation deadline. No state change, no event
    (retries within the policy are not transitions, design §3.5)."""
    result = conn.execute(
        _RECORD_RETRYABLE_FAILURE,
        (attempts, confirm_by, last_error, instruction_id, expected_state),
    )
    return _rowcount(result) == 1


def extend_deadline(
    conn: Executor,
    instruction_id: str,
    *,
    attempts: int,
    confirm_by: datetime,
    expected_state: str,
    external_ref: str | None = None,
) -> bool:
    """Record a re-dispatch that re-established the wait (a ``sent``
    instruction re-dispatched with the same key): bump the attempt count and
    extend the deadline. ``external_ref`` is stamped when given (the operator
    retry of a failed instruction records the charge id). Guarded on the
    expected state."""
    if external_ref is not None:
        result = conn.execute(
            _EXTEND_DEADLINE_WITH_REF,
            (attempts, confirm_by, external_ref, instruction_id, expected_state),
        )
    else:
        result = conn.execute(
            _EXTEND_DEADLINE, (attempts, confirm_by, instruction_id, expected_state)
        )
    return _rowcount(result) == 1


# --------------------------------------------------------------------------
# billing_state (design §2 — written only by the accept, confirmation and
# failure transactions)
# --------------------------------------------------------------------------


def upsert_state_pending(
    conn: Executor,
    *,
    order_id: str,
    order_item_id: str,
    billing_account_id: str,
    in_flight_instruction_id: str,
    in_flight_instruction_kind: str,
    transitioned_at: datetime,
) -> str:
    """Create-or-touch the billing-state entry for the grain at submission:
    state ``pending``, the in-flight reference set. Returns the entry id."""
    rows = _rows_of(conn.execute(_SELECT_STATE_BY_GRAIN, (order_id, order_item_id)))
    if rows:
        entry_id = str(rows[0][0])
        conn.execute(
            _UPDATE_STATE_IN_FLIGHT,
            (
                in_flight_instruction_id,
                in_flight_instruction_kind,
                order_id,
                order_item_id,
            ),
        )
        return entry_id
    entry_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_STATE,
        (
            entry_id,
            order_id,
            order_item_id,
            billing_account_id,
            "pending",
            transitioned_at,
            in_flight_instruction_id,
            in_flight_instruction_kind,
        ),
    )
    return entry_id


def upsert_not_billable(
    conn: Executor,
    *,
    order_id: str,
    order_item_id: str,
    billing_account_id: str,
    transitioned_at: datetime,
) -> str:
    """The non-billable outcome (D12): record ``not-billable``, no in-flight.
    Returns the entry id."""
    rows = _rows_of(conn.execute(_SELECT_STATE_BY_GRAIN, (order_id, order_item_id)))
    if rows:
        entry_id = str(rows[0][0])
        conn.execute(
            _UPSERT_NOT_BILLABLE,
            (transitioned_at, order_id, order_item_id),
        )
        return entry_id
    entry_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO billing_state "
        "(id, order_id, order_item_id, billing_account_id, state, "
        "last_transition_at) VALUES (%s, %s, %s, %s, %s, %s)",
        (
            entry_id,
            order_id,
            order_item_id,
            billing_account_id,
            "not-billable",
            transitioned_at,
        ),
    )
    return entry_id


def confirm_state(
    conn: Executor,
    *,
    order_id: str,
    order_item_id: str,
    state: str,
    transitioned_at: datetime,
    external_charge_ref: str | None,
) -> None:
    """The confirmation transaction's billing-state update (D7):
    charge-start → ``active`` with the external charge ref set; charge-stop →
    ``stopped`` with the ref **retained** (audit). In-flight cleared."""
    conn.execute(
        _CONFIRM_STATE,
        (
            state,
            transitioned_at,
            external_charge_ref,
            order_id,
            order_item_id,
        ),
    )


def fail_state(
    conn: Executor,
    *,
    order_id: str,
    order_item_id: str,
    state: str,
    transitioned_at: datetime,
) -> None:
    """The failure transaction's billing-state update (design §3.5):
    charge-start failure → ``failed``; a **charge-stop** failure keeps the
    state ``active`` (the charge is still running, the stop failed) — the
    caller passes the state to write. In-flight cleared."""
    conn.execute(
        _FAIL_STATE,
        (state, transitioned_at, order_id, order_item_id),
    )


def clear_state_in_flight(conn: Executor, in_flight_instruction_id: str) -> None:
    """Clear the in-flight reference on cancellation/failure without a
    confirmed-state change (cancel-before-dispatch: the spec requires the
    billing state unchanged)."""
    conn.execute(_CLEAR_STATE_IN_FLIGHT, (in_flight_instruction_id,))


def load_state(conn: Executor, state_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_STATE_BY_ID, (state_id,)))
    return _state_from_row(rows[0]) if rows else None


def load_state_by_grain(
    conn: Executor, *, order_id: str, order_item_id: str
) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_STATE_BY_GRAIN, (order_id, order_item_id)))
    return _state_from_row(rows[0]) if rows else None


def list_states(
    conn: Executor,
    *,
    order_id: str | None,
    order_item_id: str | None,
    billing_account_id: str | None,
    state: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    where, params = _where_and_params(
        _STATE_CONDITIONS,
        _STATE_CONDITION_ORDER,
        {
            "order_id": order_id,
            "order_item_id": order_item_id,
            "billing_account_id": billing_account_id,
            "state": state,
        },
    )
    count_rows = _rows_of(conn.execute(_COUNT_STATES + where, params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_STATES_BASE + where + _STATE_LIST_ORDER_BY + _LIST_LIMIT_OFFSET,
            params + (limit, offset),
        )
    )
    return total, [_state_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# billing_fallout (design §2 — the ops queue)
# --------------------------------------------------------------------------


def insert_fallout(
    conn: Executor,
    *,
    instruction_id: str,
    order_id: str,
    order_item_id: str,
    system_id: str,
    reason: str,
) -> str:
    """Record one fallout item (state ``open``); return its id."""
    fallout_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_FALLOUT,
        (
            fallout_id,
            instruction_id,
            order_id,
            order_item_id,
            system_id,
            reason,
            "open",
        ),
    )
    return fallout_id


def resolve_open_fallout(conn: Executor, instruction_id: str) -> bool:
    """Resolve the instruction's open fallout item (the operator-retry
    confirmation, same transaction as the billing-state update)."""
    result = conn.execute(_RESOLVE_OPEN_FALLOUT, (instruction_id,))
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
    instruction_id: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    where, params = _where_and_params(
        _FALLOUT_CONDITIONS,
        _FALLOUT_CONDITION_ORDER,
        {
            "state": state,
            "order_id": order_id,
            "order_item_id": order_item_id,
            "instruction_id": instruction_id,
        },
    )
    count_rows = _rows_of(conn.execute(_COUNT_FALLOUT + where, params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_FALLOUT_BASE + where + _LIST_ORDER_BY + _LIST_LIMIT_OFFSET,
            params + (limit, offset),
        )
    )
    return total, [_fallout_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# Outbox publish marking (design §8)
# --------------------------------------------------------------------------


def mark_outbox_published(conn: Executor, row_id: str) -> None:
    """Conditional ``published_at`` update — publisher/sweeper races are
    effect-free (a no-op means the other side won; consumers dedupe on
    ``eventId``)."""
    conn.execute(_MARK_OUTBOX_PUBLISHED, (row_id,))
