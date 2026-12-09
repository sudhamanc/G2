"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`.

Every statement is a fixed literal with ``%s`` placeholders — values are
always parameters, never interpolated into the statement text (AGENTS.md
§8.4; threat-model T-7). The ``fields=`` selection is a **post-query
projection** applied in the handler modules — it never reaches the SQL text;
the ``state`` filter and the ``{id}`` path values are bound parameters.

The PATCH content update builds its ``SET`` clause from a **fixed
identifier→expression dict** (the patchable allowlist, design §1/§11): the
identifiers are module constants, never user input, and every value is a
parameter — the SQL shape is deterministic for a given set of present fields
(the product-catalog fixed-condition pattern).

The ``product_spec_usage`` seam insert (D10/ADR-0009) writes the documented
seam columns only (``consumer_component = 'product-ordering'``,
``external_ref`` = the order id) — product-ordering never reads or deletes
that table (product-catalog owns it).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from galaxy_common.db import Executor

__all__ = [
    "CONSUMER_COMPONENT",
    "attach_ponr_report",
    "insert_cancellation",
    "insert_item",
    "insert_item_relationship",
    "insert_order",
    "insert_revision",
    "insert_spec_usage",
    "list_item_relationships",
    "list_orders",
    "load_active_cancellation",
    "load_cancellation",
    "load_order",
    "load_order_by_external_id",
    "mark_outbox_published",
    "update_cancellation_state",
    "update_order_content",
    "update_order_state",
]

#: The seam column value product-ordering writes into ``product_spec_usage``
#: (D10/ADR-0009 — the catalog's delete guard reads it; this component never
#: reads or deletes the table).
CONSUMER_COMPONENT = "product-ordering"

#: Cancellation task states that mean "active" (design §2 — one active
#: cancellation per order, enforced in the domain layer).
ACTIVE_CANCELLATION_STATES: tuple[str, ...] = ("acknowledged", "inProgress")


# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_ORDER_COLUMNS = (
    "id, external_id, state, category, description, priority, "
    "requested_start_date, requested_completion_date, order_payload, "
    "created_at, updated_at"
)

_INSERT_ORDER = (
    "INSERT INTO product_order "
    "(id, external_id, state, category, description, priority, "
    "requested_start_date, requested_completion_date, order_payload) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_SELECT_ORDER_BY_ID = f"SELECT {_ORDER_COLUMNS} FROM product_order WHERE id = %s"
_SELECT_ORDER_BY_EXTERNAL_ID = (
    f"SELECT {_ORDER_COLUMNS} FROM product_order WHERE external_id = %s"
)

_COUNT_ORDERS = "SELECT COUNT(*) FROM product_order"
_SELECT_ORDERS_BASE = f"SELECT {_ORDER_COLUMNS} FROM product_order"
#: Fixed condition literals for the collection filters (values are parameters).
_LIST_CONDITIONS: dict[str, str] = {"state": "state = %s"}
_LIST_CONDITION_ORDER: tuple[str, ...] = ("state",)
_LIST_ORDER_BY = " ORDER BY created_at DESC"
_LIST_LIMIT_OFFSET = " LIMIT %s OFFSET %s"

_ITEM_COLUMNS = (
    "id, order_id, item_key, action, quantity, product_specification_id, "
    "product_specification_version, item_payload, created_at"
)
_INSERT_ITEM = (
    "INSERT INTO product_order_item "
    "(id, order_id, item_key, action, quantity, product_specification_id, "
    "product_specification_version, item_payload) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_ITEMS = (
    "SELECT " + _ITEM_COLUMNS + " FROM product_order_item "
    "WHERE order_id = %s ORDER BY created_at"
)
_SELECT_ITEM_BY_KEY = (
    "SELECT id FROM product_order_item WHERE order_id = %s AND item_key = %s"
)

_REL_COLUMNS = "id, order_id, item_id, related_item_id, relationship_type, created_at"
_INSERT_RELATIONSHIP = (
    "INSERT INTO product_order_item_relationship "
    "(id, order_id, item_id, related_item_id, relationship_type) "
    "VALUES (%s, %s, %s, %s, %s)"
)
_SELECT_RELATIONSHIPS = (
    "SELECT " + _REL_COLUMNS + " FROM product_order_item_relationship "
    "WHERE order_id = %s ORDER BY created_at"
)
_SELECT_RELATIONSHIPS_BY_ITEM = (
    "SELECT " + _REL_COLUMNS + " FROM product_order_item_relationship "
    "WHERE order_id = %s AND item_id = %s ORDER BY created_at"
)
_SELECT_RELATIONSHIPS_BY_RELATED_ITEM = (
    "SELECT " + _REL_COLUMNS + " FROM product_order_item_relationship "
    "WHERE order_id = %s AND related_item_id = %s ORDER BY created_at"
)
_COUNT_RELATIONSHIPS = (
    "SELECT COUNT(*) FROM product_order_item_relationship WHERE order_id = %s"
)

_INSERT_REVISION = (
    "INSERT INTO product_order_revision (original_order_id, revision_order_id) "
    "VALUES (%s, %s)"
)
_SELECT_REVISIONS_OF = (
    "SELECT revision_order_id FROM product_order_revision "
    "WHERE original_order_id = %s ORDER BY created_at"
)
_SELECT_ORIGINAL_OF = (
    "SELECT original_order_id FROM product_order_revision "
    "WHERE revision_order_id = %s ORDER BY created_at"
)

_CANCELLATION_COLUMNS = (
    "id, order_id, state, cancellation_reason, requested_cancellation_date, "
    "ponr_report, effective_cancellation_date, created_at, updated_at"
)
_INSERT_CANCELLATION = (
    "INSERT INTO product_order_cancellation "
    "(id, order_id, state, cancellation_reason, requested_cancellation_date) "
    "VALUES (%s, %s, %s, %s, %s)"
)
_SELECT_CANCELLATION_BY_ID = (
    "SELECT " + _CANCELLATION_COLUMNS + " FROM product_order_cancellation WHERE id = %s"
)
_SELECT_ACTIVE_CANCELLATION = (
    "SELECT " + _CANCELLATION_COLUMNS + " FROM product_order_cancellation "
    "WHERE order_id = %s AND state = ANY(%s) ORDER BY created_at"
)
_UPDATE_CANCELLATION_STATE = (
    "UPDATE product_order_cancellation "
    "SET state = %s, effective_cancellation_date = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_CANCELLATION_PONR = (
    "UPDATE product_order_cancellation "
    "SET ponr_report = %s, updated_at = now() WHERE id = %s"
)

_INSERT_SPEC_USAGE = (
    "INSERT INTO product_spec_usage "
    "(id, specification_id, consumer_component, external_ref) "
    "VALUES (%s, %s, %s, %s)"
)

_UPDATE_ORDER_STATE = (
    "UPDATE product_order SET state = %s, updated_at = now() WHERE id = %s"
)
_UPDATE_ORDER_CONTENT = (
    "UPDATE product_order SET {sets}, updated_at = now() WHERE id = %s"
)
#: The patchable typed columns (design §1 allowlist; the jsonb-resident fields
#: — place, relatedParty, billingAccount — travel in ``order_payload``).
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

_MARK_OUTBOX_PUBLISHED = (
    "UPDATE product_ordering_outbox SET published_at = now() "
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
        "external_id": row[1],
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
        "order_id": str(row[1]),
        "item_key": str(row[2]),
        "action": str(row[3]),
        "quantity": row[4],
        "product_specification_id": str(row[5]),
        "product_specification_version": row[6],
        "item_payload": row[7] if isinstance(row[7], dict) else {},
        "created_at": _iso(row[8]),
    }


def _relationship_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "order_id": str(row[1]),
        "item_id": str(row[2]),
        "related_item_id": str(row[3]),
        "relationship_type": str(row[4]),
        "created_at": _iso(row[5]),
    }


def _cancellation_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "order_id": str(row[1]),
        "state": str(row[2]),
        "cancellation_reason": row[3],
        "requested_cancellation_date": _iso(row[4]),
        "ponr_report": row[5] if isinstance(row[5], dict) else None,
        "effective_cancellation_date": _iso(row[6]),
        "created_at": _iso(row[7]),
        "updated_at": _iso(row[8]),
    }


# --------------------------------------------------------------------------
# Read work functions
# --------------------------------------------------------------------------


def load_order(conn: Executor, order_id: str) -> dict[str, Any] | None:
    """Load one order **with** its items, relationships and revision links.

    The children are loaded with parameterized queries (showcase volumes make
    the extra round-trips negligible). Returns None when the order is unknown.
    """
    order_rows = _rows_of(conn.execute(_SELECT_ORDER_BY_ID, (order_id,)))
    if not order_rows:
        return None
    order = _order_from_row(order_rows[0])
    order["items"] = [
        _item_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_ITEMS, (order_id,)))
    ]
    order["relationships"] = [
        _relationship_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_RELATIONSHIPS, (order_id,)))
    ]
    original_rows = _rows_of(conn.execute(_SELECT_ORIGINAL_OF, (order_id,)))
    order["original_order_id"] = str(original_rows[0][0]) if original_rows else None
    revision_rows = _rows_of(conn.execute(_SELECT_REVISIONS_OF, (order_id,)))
    order["revision_order_ids"] = [str(row[0]) for row in revision_rows]
    return order


def load_order_by_external_id(
    conn: Executor, external_id: str
) -> dict[str, Any] | None:
    """Load one order by its natural key (the unique-violation resolution)."""
    order_rows = _rows_of(conn.execute(_SELECT_ORDER_BY_EXTERNAL_ID, (external_id,)))
    if not order_rows:
        return None
    return load_order(conn, str(order_rows[0][0]))


def list_orders(
    conn: Executor,
    *,
    state: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection (newest first) plus the total count.

    The ``state`` filter uses a fixed condition literal (the value is a
    parameter — T-7); ``fields=`` is **not** applied here — it is a
    post-query projection in the handler and never reaches the SQL text.
    """
    values: dict[str, Any] = {}
    if state:
        values["state"] = state
    conditions = [
        _LIST_CONDITIONS[key] for key in _LIST_CONDITION_ORDER if key in values
    ]
    params: tuple[Any, ...] = tuple(
        values[key] for key in _LIST_CONDITION_ORDER if key in values
    )
    where = " WHERE " + " AND ".join(conditions) if conditions else ""

    count_rows = _rows_of(conn.execute(_COUNT_ORDERS + where, params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_ORDERS_BASE + where + _LIST_ORDER_BY + _LIST_LIMIT_OFFSET,
            params + (limit, offset),
        )
    )
    return total, [_order_from_row(row) for row in rows]


def load_cancellation(conn: Executor, cancellation_id: str) -> dict[str, Any] | None:
    """Load one cancellation record, or None when unknown."""
    rows = _rows_of(conn.execute(_SELECT_CANCELLATION_BY_ID, (cancellation_id,)))
    if not rows:
        return None
    return _cancellation_from_row(rows[0])


def load_active_cancellation(conn: Executor, order_id: str) -> dict[str, Any] | None:
    """The order's active cancellation (state acknowledged/inProgress).

    Re-read **inside the transaction** by the cancel command (design §2 —
    confirm-vs-new-cancel races resolve to a clean 409).
    """
    rows = _rows_of(
        conn.execute(
            _SELECT_ACTIVE_CANCELLATION,
            (order_id, list(ACTIVE_CANCELLATION_STATES)),
        )
    )
    if not rows:
        return None
    return _cancellation_from_row(rows[0])


def list_item_relationships(
    conn: Executor,
    order_id: str,
    *,
    item_key: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the order's item relationships plus the total count.

    The ``productOrderItemId`` filter matches **from either side** (a
    relationship is readable from both of its items): the caller-supplied item
    key is resolved to its row id first (parameterized), then the two sides
    are queried with fixed equality conditions and merged — no ``OR`` in the
    SQL text, every value a bound parameter (T-7).
    """
    if item_key is None:
        count_rows = _rows_of(conn.execute(_COUNT_RELATIONSHIPS, (order_id,)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(
            conn.execute(
                _SELECT_RELATIONSHIPS + _LIST_LIMIT_OFFSET,
                (order_id, limit, offset),
            )
        )
        return total, [_relationship_from_row(row) for row in rows]

    item_rows = _rows_of(conn.execute(_SELECT_ITEM_BY_KEY, (order_id, item_key)))
    if not item_rows:
        return 0, []
    item_uuid = str(item_rows[0][0])
    seen: dict[str, dict[str, Any]] = {}
    for sql in (_SELECT_RELATIONSHIPS_BY_ITEM, _SELECT_RELATIONSHIPS_BY_RELATED_ITEM):
        for row in _rows_of(conn.execute(sql, (order_id, item_uuid))):
            relationship = _relationship_from_row(row)
            seen[relationship["id"]] = relationship
    merged = sorted(seen.values(), key=lambda item: str(item["created_at"]))
    return len(merged), merged[offset : offset + limit]


# --------------------------------------------------------------------------
# Write work functions
# --------------------------------------------------------------------------


def insert_order(
    conn: Executor,
    *,
    external_id: str | None,
    order_payload: dict[str, Any],
    category: str | None,
    description: str | None,
    priority: str | None,
    requested_start_date: datetime | None,
    requested_completion_date: datetime | None,
) -> str:
    """Insert an order in state ``acknowledged``; return its id.

    A ``UNIQUE(external_id)`` violation (the cross-entry natural-key
    collision, D3) raises ``psycopg.errors.UniqueViolation`` — **non-retryable
    by design**: the caller (``accept.py``) rolls back, loads the original
    order and returns the original result. The outbox row of the losing
    transaction rolls back with it (no second event).
    """
    order_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ORDER,
        (
            order_id,
            external_id,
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


def insert_item(
    conn: Executor,
    order_id: str,
    *,
    item_key: str,
    action: str,
    quantity: int | None,
    product_specification_id: str,
    product_specification_version: str | None,
    item_payload: dict[str, Any],
) -> str:
    """Insert one order item; return its row id.

    ``UNIQUE(order_id, item_key)``: a duplicate caller-supplied item id
    raises ``UniqueViolation`` — the caller maps it to a 400 naming the item
    (design §3.4 step 5).
    """
    item_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ITEM,
        (
            item_id,
            order_id,
            item_key,
            action,
            quantity,
            product_specification_id,
            product_specification_version,
            json.dumps(item_payload),
        ),
    )
    return item_id


def insert_item_relationship(
    conn: Executor,
    order_id: str,
    *,
    item_id: str,
    related_item_id: str,
    relationship_type: str,
) -> str:
    """Insert one item-relationship row (the caller validated the same-order
    constraint and the duplicate pair — D9)."""
    relationship_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_RELATIONSHIP,
        (relationship_id, order_id, item_id, related_item_id, relationship_type),
    )
    return relationship_id


def insert_revision(
    conn: Executor, *, original_order_id: str, revision_order_id: str
) -> None:
    """Insert the original↔revision link (D8 — retrievable from both orders)."""
    conn.execute(_INSERT_REVISION, (original_order_id, revision_order_id))


def insert_spec_usage(conn: Executor, *, specification_id: str, order_id: str) -> None:
    """Register one referenced catalog version in the ``product_spec_usage``
    seam (D10/ADR-0009).

    **One row per distinct referenced version** (the caller dedupes); seam
    columns only — ``consumer_component = 'product-ordering'``,
    ``external_ref`` = the order id. This component never reads or deletes the
    table (product-catalog owns it; the parity test pins the write shape, T-19).
    """
    conn.execute(
        _INSERT_SPEC_USAGE,
        (str(uuid.uuid4()), specification_id, CONSUMER_COMPONENT, order_id),
    )


def insert_cancellation(
    conn: Executor,
    *,
    order_id: str,
    state: str,
    cancellation_reason: str | None,
    requested_cancellation_date: datetime | None,
) -> str:
    """Insert a cancellation record; return its id (design §3.3)."""
    cancellation_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_CANCELLATION,
        (
            cancellation_id,
            order_id,
            state,
            cancellation_reason,
            requested_cancellation_date,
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
    """Attach the PONR fact to the cancellation record (D7 — the fact is
    stored and reported, never decided here)."""
    conn.execute(
        _UPDATE_CANCELLATION_PONR,
        (json.dumps(ponr_report), cancellation_id),
    )


def update_order_state(conn: Executor, order_id: str, new_state: str) -> None:
    """Set the order state (the transition mechanism; the caller validated it
    against :data:`product_ordering.domain.ALLOWED_TRANSITIONS`)."""
    conn.execute(_UPDATE_ORDER_STATE, (new_state, order_id))


def update_order_content(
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
    ``payload`` is the full replacement ``order_payload`` jsonb when a
    jsonb-resident field (place/relatedParty/billingAccount) changed.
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
            "UPDATE product_order SET updated_at = now() WHERE id = %s",
            (order_id,),
        )
        return
    sql = _UPDATE_ORDER_CONTENT.format(sets=", ".join(sets))
    conn.execute(sql, tuple(params) + (order_id,))


# --------------------------------------------------------------------------
# Outbox publish marking (design §7)
# --------------------------------------------------------------------------


def mark_outbox_published(conn: Executor, row_id: str) -> None:
    """Conditional ``published_at`` update — publisher/sweeper races are
    effect-free (a no-op means the other side won; consumers dedupe on
    ``eventId``)."""
    conn.execute(_MARK_OUTBOX_PUBLISHED, (row_id,))
