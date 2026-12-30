"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`.

Statements that interpolate identifiers (column lists, table names, ORDER BY
terms) are composed through the validated :mod:`galaxy_common.db` helpers
(``select_from`` / ``count_from`` / ``update_from`` — AGENTS.md §8.4,
ADR-0033): identifiers are validated fail-closed at composition time and
every value stays a ``%s``-bound parameter, never interpolated into the
statement text (threat-model T-7). The ``fields=`` selection is a
**post-query projection** applied in the handler modules — it never reaches
the SQL text; the ``state`` / ``productOrderId`` filters and the ``{id}``
path values are bound parameters.

The PATCH content update builds its ``SET`` clause from a **fixed
identifier→expression dict** (the patchable allowlist, design §1/§11): the
identifiers are module constants, never user input, and every value is a
parameter — the SQL shape is deterministic for a given set of present fields
(the product-catalog fixed-condition pattern).

Customer scoping (scope-order-reads-to-assigned-customers, ADR-0049): the
collection predicate joins the product-ordering-owned
``product_order_customer`` projection read-only on the service order's typed
``product_order_id``; this component never writes that table and never reads
the product-ordering ``product_order`` table or its stored payload. The
``customer_key`` list travels as a bound ``ANY(%s)`` parameter.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from galaxy_common.db import Executor, count_from, select_from, update_from

__all__ = [
    "ACTIVE_CANCELLATION_STATES",
    "attach_ponr_report",
    "insert_cancellation",
    "insert_decomposition_run",
    "insert_revision",
    "insert_service_order",
    "insert_service_order_item",
    "list_product_order_customers",
    "list_service_orders",
    "load_active_cancellation",
    "load_cancellation",
    "load_decomposition_run",
    "load_items",
    "load_revision_by_revision_order",
    "load_service_order",
    "load_service_orders_by_product_order",
    "service_order_product_order_id",
    "update_cancellation_state",
    "update_item_ponr",
    "update_service_order_content",
    "update_service_order_item",
    "update_service_order_state",
]

#: Cancellation task states that mean "active" (design §2 — one active
#: cancellation per service order, enforced in the domain layer).
ACTIVE_CANCELLATION_STATES: tuple[str, ...] = ("accepted", "inProgress")


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_ORDER_COLUMNS: tuple[str, ...] = (
    "id",
    "product_order_id",
    "state",
    "category",
    "description",
    "priority",
    "requested_start_date",
    "requested_completion_date",
    "order_payload",
    "created_at",
    "updated_at",
)

_INSERT_ORDER = (
    "INSERT INTO service_order "
    "(id, product_order_id, state, category, description, priority, "
    "requested_start_date, requested_completion_date, order_payload) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_SELECT_ORDER_BY_ID = select_from(_ORDER_COLUMNS, "service_order", where=("id = %s",))
_SELECT_ORDERS_BY_PRODUCT_ORDER = select_from(
    _ORDER_COLUMNS,
    "service_order",
    where=("product_order_id = %s",),
    order_by=("created_at",),
)

#: Fixed condition literals for the collection filters (values are parameters).
#: ``scope`` is the customer-scope predicate appended after ``state`` and
#: ``product_order_id`` in fixed order; the bound value is the caller's sorted
#: assigned-customer key list (design › Data model §3).
_LIST_SCOPED_CONDITION = (
    "EXISTS (SELECT 1 FROM product_order_customer c "
    "WHERE c.product_order_id::text = service_order.product_order_id "
    "AND c.customer_key = ANY(%s))"
)
_LIST_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "product_order_id": "product_order_id = %s",
    "scope": _LIST_SCOPED_CONDITION,
}
_LIST_CONDITION_ORDER: tuple[str, ...] = ("state", "product_order_id", "scope")

#: The product order's effective customer keys (read-only projection lookup;
#: the bound parameter is a validated product-order id).
_SELECT_PRODUCT_ORDER_CUSTOMERS = (
    "SELECT customer_key FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
#: The service order's originating product order id (parent lookup for the
#: cancellation read — no item load).
_SELECT_SERVICE_ORDER_PRODUCT_ORDER_ID = (
    "SELECT product_order_id FROM service_order WHERE id = %s"
)

_ITEM_COLUMNS = (
    "id, service_order_id, action, state, product_order_item_id, "
    "service_specification_id, service_role, site_id, rule_version_id, "
    "rule_version_number, last_applied_revision_id, past_ponr, ponr_details, "
    "characteristics, created_at, updated_at"
)
_INSERT_ITEM = (
    "INSERT INTO service_order_item "
    "(id, service_order_id, action, state, product_order_item_id, "
    "service_specification_id, service_role, site_id, rule_version_id, "
    "rule_version_number, characteristics) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_ITEMS = (
    "SELECT " + _ITEM_COLUMNS + " FROM service_order_item "
    "WHERE service_order_id = %s ORDER BY created_at"
)
_SELECT_ITEM_BY_ID = (
    "SELECT " + _ITEM_COLUMNS + " FROM service_order_item WHERE id = %s"
)
_UPDATE_ITEM = (
    "UPDATE service_order_item "
    "SET action = %s, characteristics = %s, last_applied_revision_id = %s, "
    "updated_at = now() WHERE id = %s"
)
_UPDATE_ITEM_PONR = (
    "UPDATE service_order_item "
    "SET past_ponr = %s, ponr_details = %s, updated_at = now() WHERE id = %s"
)

_RUN_COLUMNS = (
    "id, product_order_id, kind, status, referenced_product_order_id, "
    "service_order_id, failure_report, rule_versions_used, correlation_id, "
    "completed_at"
)
_INSERT_RUN = (
    "INSERT INTO decomposition_run "
    "(id, product_order_id, kind, status, referenced_product_order_id, "
    "service_order_id, failure_report, rule_versions_used, correlation_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_RUN_BY_PRODUCT_ORDER = (
    "SELECT " + _RUN_COLUMNS + " FROM decomposition_run WHERE product_order_id = %s"
)

_CANCELLATION_COLUMNS = (
    "id, service_order_id, state, cancellation_reason, "
    "requested_cancellation_date, effective_cancellation_date, "
    "completion_message, ponr_report, created_at, updated_at"
)
_INSERT_CANCELLATION = (
    "INSERT INTO service_order_cancellation "
    "(id, service_order_id, state, cancellation_reason, "
    "requested_cancellation_date, completion_message) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)
_SELECT_CANCELLATION_BY_ID = (
    "SELECT " + _CANCELLATION_COLUMNS + " FROM service_order_cancellation WHERE id = %s"
)
_SELECT_ACTIVE_CANCELLATION = (
    "SELECT " + _CANCELLATION_COLUMNS + " FROM service_order_cancellation "
    "WHERE service_order_id = %s AND state = ANY(%s) ORDER BY created_at"
)
_UPDATE_CANCELLATION_STATE = (
    "UPDATE service_order_cancellation "
    "SET state = %s, effective_cancellation_date = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_CANCELLATION_PONR = (
    "UPDATE service_order_cancellation "
    "SET ponr_report = %s, updated_at = now() WHERE id = %s"
)

_INSERT_REVISION = (
    "INSERT INTO service_order_revision "
    "(id, service_order_id, revision_order_id, outcome, details) "
    "VALUES (%s, %s, %s, %s, %s)"
)
_SELECT_REVISION_BY_REVISION_ORDER = (
    "SELECT id, service_order_id, revision_order_id, outcome, details, "
    "created_at FROM service_order_revision "
    "WHERE revision_order_id = %s ORDER BY created_at"
)

_UPDATE_ORDER_STATE = (
    "UPDATE service_order SET state = %s, updated_at = now() WHERE id = %s"
)
#: The OCC-safe variant: the UPDATE only lands when the stored state is still
#: the one the caller re-loaded inside its transaction (design §2 OCC table,
#: T-16 — a lost race becomes zero rows, never a silent overwrite).
_UPDATE_ORDER_STATE_IF_STATE = (
    "UPDATE service_order SET state = %s, updated_at = now() "
    "WHERE id = %s AND state = %s"
)
#: The patchable typed columns (design §1 allowlist; the jsonb-resident field
#: — relatedParty — travels in ``order_payload``).
_PATCHABLE_COLUMNS: dict[str, str] = {
    "description": "description = %s",
    "category": "category = %s",
    "priority": "priority = %s",
    "requestedStartDate": "requested_start_date = %s",
    "requestedCompletionDate": "requested_completion_date = %s",
}
_PATCHABLE_ORDER: tuple[str, ...] = (
    "description",
    "category",
    "priority",
    "requestedStartDate",
    "requestedCompletionDate",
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


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _order_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    payload = row[8] if isinstance(row[8], dict) else {}
    return {
        "id": str(row[0]),
        "product_order_id": str(row[1]),
        "state": str(row[2]),
        "category": row[3],
        "description": row[4],
        "priority": row[5],
        "requested_start_date": _iso(row[6]),
        "requested_completion_date": _iso(row[7]),
        "order_payload": payload,
        "created_at": _iso(row[9]),
        "updated_at": _iso(row[10]),
    }


def _item_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "service_order_id": str(row[1]),
        "action": str(row[2]),
        "state": str(row[3]),
        "product_order_item_id": str(row[4]),
        "service_specification_id": str(row[5]),
        "service_role": row[6],
        "site_id": row[7],
        "rule_version_id": str(row[8]),
        "rule_version_number": row[9],
        "last_applied_revision_id": row[10],
        "past_ponr": bool(row[11]),
        "ponr_details": row[12] if isinstance(row[12], dict) else None,
        "characteristics": row[13] if isinstance(row[13], dict) else {},
        "created_at": _iso(row[14]),
        "updated_at": _iso(row[15]),
    }


def _run_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "product_order_id": str(row[1]),
        "kind": str(row[2]),
        "status": str(row[3]),
        "referenced_product_order_id": row[4],
        "service_order_id": str(row[5]) if row[5] is not None else None,
        "failure_report": row[6] if isinstance(row[6], dict) else None,
        "rule_versions_used": (row[7] if isinstance(row[7], list) else []),
        "correlation_id": str(row[8]),
        "completed_at": _iso(row[9]),
    }


def _cancellation_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "service_order_id": str(row[1]),
        "state": str(row[2]),
        "cancellation_reason": row[3],
        "requested_cancellation_date": _iso(row[4]),
        "effective_cancellation_date": _iso(row[5]),
        "completion_message": row[6],
        "ponr_report": row[7] if isinstance(row[7], dict) else None,
        "created_at": _iso(row[8]),
        "updated_at": _iso(row[9]),
    }


def _revision_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "service_order_id": str(row[1]),
        "revision_order_id": str(row[2]),
        "outcome": str(row[3]),
        "details": row[4] if isinstance(row[4], list) else None,
        "created_at": _iso(row[5]),
    }


# --------------------------------------------------------------------------
# Read work functions
# --------------------------------------------------------------------------


def load_service_order(conn: Executor, order_id: str) -> dict[str, Any] | None:
    """Load one service order **with** its items.

    The children are loaded with a parameterized query (showcase volumes make
    the extra round-trip negligible). Returns None when the order is unknown.
    """
    order_rows = _rows_of(conn.execute(_SELECT_ORDER_BY_ID, (order_id,)))
    if not order_rows:
        return None
    order = _order_from_row(order_rows[0])
    order["items"] = [
        _item_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_ITEMS, (order_id,)))
    ]
    return order


def load_service_orders_by_product_order(
    conn: Executor, product_order_id: str
) -> list[dict[str, Any]]:
    """The product order's service orders, each with its items (the
    cancellation/revision propagation load; design §2 async index)."""
    orders: list[dict[str, Any]] = []
    for row in _rows_of(
        conn.execute(_SELECT_ORDERS_BY_PRODUCT_ORDER, (product_order_id,))
    ):
        order = _order_from_row(row)
        order["items"] = [
            _item_from_row(item_row)
            for item_row in _rows_of(conn.execute(_SELECT_ITEMS, (order["id"],)))
        ]
        orders.append(order)
    return orders


def list_service_orders(
    conn: Executor,
    *,
    state: str | None,
    product_order_id: str | None,
    offset: int,
    limit: int,
    customer_scope: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection (newest first) plus the total count.

    The ``state`` / ``product_order_id`` filters use fixed condition literals
    (the values are parameters — T-7); ``fields=`` is **not** applied here —
    it is a post-query projection in the handler and never reaches the SQL
    text.

    ``customer_scope`` is the caller's assigned-customer key list: ``None``
    means unrestricted (the existing SQL is unchanged); a list restricts the
    page and the total to service orders whose ``product_order_id`` has a
    matching ``product_order_customer`` row (design › Data model §3). An
    empty list matches nothing and returns ``(0, [])`` without error. The
    count and the page share one condition list and bound parameter prefix.
    """
    values: dict[str, Any] = {}
    if state:
        values["state"] = state
    if product_order_id:
        values["product_order_id"] = product_order_id
    if customer_scope is not None:
        values["scope"] = list(customer_scope)
    conditions = [
        _LIST_CONDITIONS[key] for key in _LIST_CONDITION_ORDER if key in values
    ]
    params: tuple[Any, ...] = tuple(
        values[key] for key in _LIST_CONDITION_ORDER if key in values
    )

    count_rows = _rows_of(
        conn.execute(count_from("service_order", where=conditions), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _ORDER_COLUMNS,
                "service_order",
                where=conditions,
                order_by=("created_at DESC",),
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_order_from_row(row) for row in rows]


def list_product_order_customers(conn: Executor, product_order_id: str) -> list[str]:
    """The product order's effective customer keys (read-only projection
    lookup, ordered by ``customer_key`` for deterministic serialization)."""
    return [
        str(row[0])
        for row in _rows_of(
            conn.execute(_SELECT_PRODUCT_ORDER_CUSTOMERS, (product_order_id,))
        )
    ]


def service_order_product_order_id(conn: Executor, service_order_id: str) -> str | None:
    """The service order's originating product order id, or None when the
    service order is unknown (parent lookup without loading items)."""
    rows = _rows_of(
        conn.execute(_SELECT_SERVICE_ORDER_PRODUCT_ORDER_ID, (service_order_id,))
    )
    if not rows:
        return None
    value = rows[0][0]
    return str(value) if value is not None else None


def load_items(conn: Executor, service_order_id: str) -> list[dict[str, Any]]:
    """The service order's items (child load on read)."""
    return [
        _item_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_ITEMS, (service_order_id,)))
    ]


def load_item(conn: Executor, item_id: str) -> dict[str, Any] | None:
    """One item by its server-assigned id, or None (the report's itemId check)."""
    rows = _rows_of(conn.execute(_SELECT_ITEM_BY_ID, (item_id,)))
    if not rows:
        return None
    return _item_from_row(rows[0])


def load_decomposition_run(
    conn: Executor, product_order_id: str
) -> dict[str, Any] | None:
    """The run record for a product order (the unique key's row)."""
    rows = _rows_of(conn.execute(_SELECT_RUN_BY_PRODUCT_ORDER, (product_order_id,)))
    if not rows:
        return None
    return _run_from_row(rows[0])


def load_cancellation(conn: Executor, cancellation_id: str) -> dict[str, Any] | None:
    """Load one cancellation record, or None when unknown."""
    rows = _rows_of(conn.execute(_SELECT_CANCELLATION_BY_ID, (cancellation_id,)))
    if not rows:
        return None
    return _cancellation_from_row(rows[0])


def load_active_cancellation(
    conn: Executor, service_order_id: str
) -> dict[str, Any] | None:
    """The service order's active cancellation (state accepted/inProgress).

    Re-read **inside the transaction** by the cancel command (design §2 —
    confirm-vs-new-cancel races resolve to a clean 409).
    """
    rows = _rows_of(
        conn.execute(
            _SELECT_ACTIVE_CANCELLATION,
            (service_order_id, list(ACTIVE_CANCELLATION_STATES)),
        )
    )
    if not rows:
        return None
    return _cancellation_from_row(rows[0])


def load_revision_by_revision_order(
    conn: Executor, revision_order_id: str
) -> dict[str, Any] | None:
    """The revision traceability row for a revision product order id (the
    contract's ``DecompositionRun.revisionReport`` assembly; design §2)."""
    rows = _rows_of(
        conn.execute(_SELECT_REVISION_BY_REVISION_ORDER, (revision_order_id,))
    )
    if not rows:
        return None
    return _revision_from_row(rows[0])


# --------------------------------------------------------------------------
# Write work functions
# --------------------------------------------------------------------------


def insert_service_order(
    conn: Executor,
    *,
    product_order_id: str,
    order_payload: dict[str, Any],
    category: str | None,
    description: str | None,
    priority: str | None,
    requested_start_date: datetime | None,
    requested_completion_date: datetime | None,
) -> str:
    """Insert a service order in state ``acknowledged``; return its id.

    A ``UNIQUE(decomposition_run.product_order_id)`` violation is raised by
    :func:`insert_decomposition_run` (the idempotency guard lives there), not
    by this table — ``product_order_id`` is deliberately not unique here
    (design §2/D7).
    """
    order_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ORDER,
        (
            order_id,
            product_order_id,
            "acknowledged",
            category,
            description,
            priority,
            requested_start_date,
            requested_completion_date,
            json.dumps(order_payload),
        ),
    )
    return order_id


def insert_service_order_item(
    conn: Executor,
    service_order_id: str,
    *,
    product_order_item_id: str,
    service_specification_id: str,
    service_role: str | None,
    site_id: str | None,
    rule_version_id: str,
    rule_version_number: int,
    characteristics: dict[str, Any],
    action: str = "add",
) -> str:
    """Insert one decomposition-result item; return its row id."""
    item_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ITEM,
        (
            item_id,
            service_order_id,
            action,
            "acknowledged",
            product_order_item_id,
            service_specification_id,
            service_role,
            site_id,
            rule_version_id,
            rule_version_number,
            json.dumps(characteristics),
        ),
    )
    return item_id


def update_service_order_item(
    conn: Executor,
    item_id: str,
    *,
    action: str,
    characteristics: dict[str, Any],
    last_applied_revision_id: str,
) -> None:
    """Update an item in place (the revision path — pre-PONR work only; the
    caller validated the PONR fact). Every update is stamped with the
    revision id (design D10)."""
    conn.execute(
        _UPDATE_ITEM,
        (action, json.dumps(characteristics), last_applied_revision_id, item_id),
    )


def update_item_ponr(
    conn: Executor, item_id: str, *, ponr_details: dict[str, Any]
) -> None:
    """Store the per-item PONR fact (monotonic ``true``-only — the caller
    checked the current state; D9/T-19)."""
    conn.execute(
        _UPDATE_ITEM_PONR,
        (True, json.dumps(ponr_details), item_id),
    )


def insert_decomposition_run(
    conn: Executor,
    *,
    product_order_id: str,
    kind: str,
    status: str,
    referenced_product_order_id: str | None,
    service_order_id: str | None,
    failure_report: dict[str, Any] | None,
    rule_versions_used: list[dict[str, Any]],
    correlation_id: str,
) -> str:
    """Insert the run record; return its id.

    ``UNIQUE(product_order_id)`` is the **cross-entry idempotency guard**
    (D5): a concurrent trigger raises ``psycopg.errors.UniqueViolation`` —
    **non-retryable by design**: the caller rolls back, loads the original
    run and returns the original result. The outbox row of the losing
    transaction rolls back with it (no second event).
    """
    run_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_RUN,
        (
            run_id,
            product_order_id,
            kind,
            status,
            referenced_product_order_id,
            service_order_id,
            json.dumps(failure_report) if failure_report is not None else None,
            json.dumps(rule_versions_used),
            correlation_id,
        ),
    )
    return run_id


def insert_cancellation(
    conn: Executor,
    *,
    service_order_id: str,
    state: str,
    cancellation_reason: str | None,
    requested_cancellation_date: datetime | None,
    completion_message: str | None = None,
) -> str:
    """Insert a cancellation record; return its id (design §3.3)."""
    cancellation_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_CANCELLATION,
        (
            cancellation_id,
            service_order_id,
            state,
            cancellation_reason,
            requested_cancellation_date,
            completion_message,
        ),
    )
    return cancellation_id


def update_cancellation_state(
    conn: Executor,
    cancellation_id: str,
    *,
    state: str,
    effective_cancellation_date: datetime | None,
) -> None:
    """Move the cancellation record's task state (caller validated)."""
    conn.execute(
        _UPDATE_CANCELLATION_STATE,
        (state, effective_cancellation_date, cancellation_id),
    )


def attach_ponr_report(
    conn: Executor, cancellation_id: str, ponr_report: dict[str, Any]
) -> None:
    """Attach the PONR fact to a **blocked** cancellation record (design
    §3.3 — the service order is not cancelled; the report is durable)."""
    conn.execute(
        _UPDATE_CANCELLATION_PONR,
        (json.dumps(ponr_report), cancellation_id),
    )


def insert_revision(
    conn: Executor,
    *,
    service_order_id: str,
    revision_order_id: str,
    outcome: str,
    details: list[dict[str, Any]],
) -> str:
    """Insert the revision traceability row (D10); return its id."""
    revision_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_REVISION,
        (
            revision_id,
            service_order_id,
            revision_order_id,
            outcome,
            json.dumps(details),
        ),
    )
    return revision_id


def update_service_order_state(
    conn: Executor, order_id: str, new_state: str, *, expected_state: str | None = None
) -> bool:
    """Set the service order state (the transition mechanism; the caller
    validated it against :data:`service_ordering.domain.ALLOWED_TRANSITIONS`).

    With ``expected_state`` the UPDATE is **conditional**
    (``WHERE id = %s AND state = %s``) and the return value says whether the
    row was updated: ``False`` means the state changed since the caller's
    in-transaction reload — a lost race the caller must treat as a clean 409
    (direct command) or a no-op (event path), never overwrite (design §2 OCC
    table, T-16). Without ``expected_state`` the update is unconditional and
    always returns ``True``.
    """
    if expected_state is None:
        conn.execute(_UPDATE_ORDER_STATE, (new_state, order_id))
        return True
    cursor = conn.execute(
        _UPDATE_ORDER_STATE_IF_STATE, (new_state, order_id, expected_state)
    )
    # Executors that do not report a rowcount keep the unconditional
    # semantics (the in-transaction reload is the primary guarantee).
    return bool(getattr(cursor, "rowcount", 1))


def update_service_order_content(
    conn: Executor,
    order_id: str,
    *,
    typed: dict[str, Any] | None,
    payload: dict[str, Any] | None,
) -> None:
    """Apply a merge-patch content edit (the caller validated the state guard
    and the closed allowlist).

    ``typed`` maps the patchable field names to their column values (the
    ``SET`` clause is built from the **fixed** :data:`_PATCHABLE_COLUMNS`
    dict — identifiers are module constants, values are parameters);
    ``payload`` is the full replacement ``order_payload`` jsonb when the
    jsonb-resident field (relatedParty) changed.
    """
    sets: list[str] = []
    params: list[Any] = []
    for key in _PATCHABLE_ORDER:
        if typed and key in typed:
            sets.append(_PATCHABLE_COLUMNS[key])
            params.append(typed[key])
    if payload is not None:
        sets.append("order_payload = %s")
        params.append(json.dumps(payload))
    if not sets:
        # Only a touch (no field changed) — still update updated_at.
        conn.execute(
            "UPDATE service_order SET updated_at = now() WHERE id = %s",
            (order_id,),
        )
        return
    conn.execute(
        update_from(
            "service_order",
            set_fragments=(*sets, "updated_at = now()"),
            where=("id = %s",),
        ),
        tuple(params) + (order_id,),
    )
