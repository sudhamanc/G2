"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`.

Every statement is a fixed literal with ``%s`` placeholders — values are
always parameters, never interpolated into the statement text (AGENTS.md
§8.4; threat-model T-7). The ``fields=`` selection is a **post-query
projection** applied in the handler modules — it never reaches the SQL text;
the ``state`` filter and the ``{id}`` path values are bound parameters.

Statements that interpolate identifiers (column lists, ORDER BY terms, WHERE /
SET fragment joining) are composed through the validated ``galaxy_common.db``
helpers (``select_from``, ``count_from``, ``update_from`` — AGENTS.md §8.4,
ADR-0033); identifiers are validated fail-closed and values stay ``%s``-bound.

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
from datetime import UTC, datetime
from typing import Any

from galaxy_common.db import Executor, count_from, select_from, update_from

__all__ = [
    "CONSUMER_COMPONENT",
    "attach_ponr_report",
    "audit_entity_exists",
    "copy_order_customers",
    "insert_cancellation",
    "insert_contracted_value_rule",
    "insert_item",
    "insert_item_relationship",
    "insert_order",
    "insert_revision",
    "insert_routing_rule",
    "insert_spec_usage",
    "list_active_contracted_value_rules",
    "list_active_routing_rules",
    "list_audit_records",
    "list_contracted_value_rules",
    "list_item_relationships",
    "list_order_customer_rows",
    "list_order_customers",
    "list_orders",
    "list_revision_ids",
    "list_routing_rules",
    "load_active_cancellation",
    "load_cancellation",
    "load_contracted_value_rule",
    "load_order",
    "load_order_by_external_id",
    "load_order_payload",
    "load_routing_rule",
    "max_contracted_value_priority",
    "max_routing_priority",
    "replace_order_customers",
    "update_cancellation_state",
    "update_contracted_value_rule",
    "update_order_content",
    "update_order_state",
    "update_routing_rule",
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

_ORDER_COLUMNS: tuple[str, ...] = (
    "id",
    "external_id",
    "state",
    "category",
    "description",
    "priority",
    "requested_start_date",
    "requested_completion_date",
    "expected_completion_date",
    "order_payload",
    "agreement_reference_id",
    "agreement_reference_href",
    "intake_path",
    "contracted_value_validation",
    "created_at",
    "updated_at",
    "order_classification",
    "parent_order_id",
    "project_external_id",
)

_INSERT_ORDER = (
    "INSERT INTO product_order "
    "(id, external_id, state, category, description, priority, "
    "requested_start_date, requested_completion_date, "
    "expected_completion_date, order_payload, "
    "agreement_reference_id, agreement_reference_href, intake_path, "
    "contracted_value_validation) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_SELECT_ORDER_BY_ID = select_from(_ORDER_COLUMNS, "product_order", where=("id = %s",))
_SELECT_ORDER_BY_EXTERNAL_ID = select_from(
    _ORDER_COLUMNS, "product_order", where=("external_id = %s",)
)

#: Fixed scoped-collection predicate (task 2.2; design › Data model §3): the
#: customer keys are a bound ``ANY(%s)`` list parameter, never interpolated
#: (T-19). Appended after the ``state`` condition in fixed order.
_LIST_SCOPED_CONDITION = (
    "EXISTS (SELECT 1 FROM product_order_customer c "
    "WHERE c.product_order_id = product_order.id "
    "AND c.customer_key = ANY(%s))"
)
#: Fixed condition literals for the collection filters (values are parameters).
_LIST_CONDITIONS: dict[str, str] = {
    "state": "state = %s",
    "scope": _LIST_SCOPED_CONDITION,
}
_LIST_CONDITION_ORDER: tuple[str, ...] = ("state", "scope")
_LIST_ORDER_BY: tuple[str, ...] = ("created_at DESC",)

_ITEM_COLUMNS = (
    "id, order_id, item_key, action, quantity, product_specification_id, "
    "product_specification_version, item_payload, installed_base_entry_id, "
    "installed_base_inventory_type, installed_base_source_system, "
    "installed_base_read_at, created_at"
)
_INSERT_ITEM = (
    "INSERT INTO product_order_item "
    "(id, order_id, item_key, action, quantity, product_specification_id, "
    "product_specification_version, item_payload, installed_base_entry_id, "
    "installed_base_inventory_type, installed_base_source_system, "
    "installed_base_read_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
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

#: Order-customer projection statements (task 2.2; ADR-0049; design › Data
#: model §2). Fixed literals — every value is a bound parameter.
_DELETE_ORDER_CUSTOMERS = (
    "DELETE FROM product_order_customer WHERE product_order_id = %s"
)
_INSERT_ORDER_CUSTOMER = (
    "INSERT INTO product_order_customer "
    "(product_order_id, customer_key, inherited) VALUES (%s, %s, %s)"
)
_SELECT_ORDER_CUSTOMERS = (
    "SELECT customer_key FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
_SELECT_ORDER_CUSTOMER_ROWS = (
    "SELECT customer_key, inherited FROM product_order_customer "
    "WHERE product_order_id = %s ORDER BY customer_key"
)
_SELECT_ORDER_PAYLOAD = "SELECT order_payload FROM product_order WHERE id = %s"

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
#: The patchable typed columns (design §1 allowlist; the jsonb-resident fields
#: — place, relatedParty, billingAccount — travel in ``order_payload``).
_PATCHABLE_COLUMNS: dict[str, str] = {
    "description": "description = %s",
    "category": "category = %s",
    "priority": "priority = %s",
    "requestedStartDate": "requested_start_date = %s",
    "requestedCompletionDate": "requested_completion_date = %s",
    "expectedCompletionDate": "expected_completion_date = %s",
}
_PATCHABLE_ORDER: tuple[str, ...] = (
    "description",
    "category",
    "priority",
    "requestedStartDate",
    "requestedCompletionDate",
    "expectedCompletionDate",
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
    payload = row[9] if isinstance(row[9], dict) else {}
    validation = row[13] if isinstance(row[13], dict) else None
    return {
        "id": str(row[0]),
        "external_id": row[1],
        "state": str(row[2]),
        "category": row[3],
        "description": row[4],
        "priority": row[5],
        "requested_start_date": _iso(row[6]),
        "requested_completion_date": _iso(row[7]),
        "expected_completion_date": _iso(row[8]),
        "order_payload": payload,
        "agreement_reference_id": row[10],
        "agreement_reference_href": row[11],
        "intake_path": row[12],
        "contracted_value_validation": validation,
        "created_at": _iso(row[14]),
        "updated_at": _iso(row[15]),
        # The hierarchy columns (migrations 0028-0030; positional indices kept
        # in lockstep with ``_ORDER_COLUMNS``).
        "order_classification": row[16],
        "parent_order_id": str(row[17]) if row[17] is not None else None,
        "project_external_id": row[18],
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
        "installed_base_entry_id": row[8],
        "installed_base_inventory_type": row[9],
        "installed_base_source_system": row[10],
        "installed_base_read_at": _iso(row[11]),
        "created_at": _iso(row[12]),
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
    customer_scope: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection (newest first) plus the total count.

    The ``state`` filter and, when ``customer_scope`` is not ``None``, the
    fixed customer-scope predicate are applied in fixed condition order with
    bound parameters only (T-7/T-19). The same condition list and params
    prefix feed the count and the page, so ``X-Total-Count``/``X-Result-Count``
    and the page come from one predicate. ``None`` keeps the unrestricted
    query unchanged; ``[]`` matches nothing (``= ANY('{}')``). ``fields=`` is
    **not** applied here — it is a post-query projection in the handler and
    never reaches the SQL text.
    """
    values: dict[str, Any] = {}
    if state:
        values["state"] = state
    if customer_scope is not None:
        values["scope"] = list(customer_scope)
    conditions = [
        _LIST_CONDITIONS[key] for key in _LIST_CONDITION_ORDER if key in values
    ]
    params: tuple[Any, ...] = tuple(
        values[key] for key in _LIST_CONDITION_ORDER if key in values
    )

    count_rows = _rows_of(
        conn.execute(count_from("product_order", where=conditions), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            select_from(
                _ORDER_COLUMNS,
                "product_order",
                where=conditions,
                order_by=_LIST_ORDER_BY,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_order_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# Order-customer projection helpers (task 2.2; ADR-0049; design › Data model
# §§2–3)
# --------------------------------------------------------------------------


def replace_order_customers(
    conn: Executor,
    order_id: str,
    customer_keys: list[str],
    *,
    inherited: bool = False,
) -> None:
    """Replace an order's projection rows (delete, then insert each key).

    Runs inside the caller's order write transaction so the order content and
    the projection commit or roll back together (T-25). Keys are bound
    parameters; an empty ``customer_keys`` leaves the order with zero rows.
    """
    conn.execute(_DELETE_ORDER_CUSTOMERS, (order_id,))
    for customer_key in customer_keys:
        conn.execute(_INSERT_ORDER_CUSTOMER, (order_id, customer_key, inherited))


def copy_order_customers(
    conn: Executor,
    *,
    source_order_id: str,
    target_order_id: str,
    inherited: bool = True,
) -> None:
    """Copy the source order's current customer keys to the target order.

    The revision-inheritance write (design › Data model §2): the target order
    is new or was just cleared, so no conflict target is needed. A source with
    no rows copies nothing (the target stays with zero rows, fail closed).
    """
    rows = _rows_of(conn.execute(_SELECT_ORDER_CUSTOMERS, (source_order_id,)))
    for row in rows:
        conn.execute(_INSERT_ORDER_CUSTOMER, (target_order_id, str(row[0]), inherited))


def list_order_customers(conn: Executor, order_id: str) -> list[str]:
    """The order's effective customer keys, sorted deterministically."""
    rows = _rows_of(conn.execute(_SELECT_ORDER_CUSTOMERS, (order_id,)))
    return sorted(str(row[0]) for row in rows)


def list_order_customer_rows(conn: Executor, order_id: str) -> list[tuple[str, bool]]:
    """The order's effective customer rows with their ``inherited`` provenance."""
    rows = _rows_of(conn.execute(_SELECT_ORDER_CUSTOMER_ROWS, (order_id,)))
    return [(str(row[0]), bool(row[1])) for row in rows]


def load_order_payload(conn: Executor, order_id: str) -> dict[str, Any] | None:
    """The order's stored payload (``None`` when the order is unknown)."""
    rows = _rows_of(conn.execute(_SELECT_ORDER_PAYLOAD, (order_id,)))
    if not rows:
        return None
    payload = rows[0][0]
    return payload if isinstance(payload, dict) else {}


def list_revision_ids(conn: Executor, order_id: str) -> list[str]:
    """The revisions that supplement ``order_id`` (in ``created_at`` order)."""
    rows = _rows_of(conn.execute(_SELECT_REVISIONS_OF, (order_id,)))
    return [str(row[0]) for row in rows]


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
                _SELECT_RELATIONSHIPS + " LIMIT %s OFFSET %s",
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
    expected_completion_date: datetime | None = None,
    agreement_reference_id: str | None = None,
    agreement_reference_href: str | None = None,
    intake_path: str | None = None,
    contracted_value_validation: dict[str, Any] | None = None,
) -> str:
    """Insert an order in state ``acknowledged``; return its id.

    The intake additions (task 4.3): ``agreement_reference_id``/
    ``agreement_reference_href`` (the TMF651 reference, agreement-path orders
    and transactional-path orders that carry one — D14), ``intake_path``
    (server-assigned at acceptance — D12) and ``contracted_value_validation``
    (the passing-checks results blob, agreement-path orders only).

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
            expected_completion_date,
            json.dumps(order_payload),
            agreement_reference_id,
            agreement_reference_href,
            intake_path,
            json.dumps(contracted_value_validation)
            if contracted_value_validation is not None
            else None,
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
    installed_base_entry_id: str | None = None,
    installed_base_inventory_type: str | None = None,
    installed_base_source_system: str | None = None,
    installed_base_read_at: datetime | None = None,
) -> str:
    """Insert one order item; return its row id.

    ``UNIQUE(order_id, item_key)``: a duplicate caller-supplied item id
    raises ``UniqueViolation`` — the caller maps it to a 400 naming the item
    (design §3.4 step 5). The four ``installed_base_*`` columns record the
    validated installed-base reference on a lifecycle item (add-installed-
    base-read-and-adopt task 5.3 — written in the same transaction as the
    order).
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
            installed_base_entry_id,
            installed_base_inventory_type,
            installed_base_source_system,
            installed_base_read_at,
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
    sql = update_from(
        "product_order",
        set_fragments=(*sets, "updated_at = now()"),
        where=("id = %s",),
    )
    conn.execute(sql, tuple(params) + (order_id,))


# --------------------------------------------------------------------------
# Intake routing rules + contracted-value validation rules (tasks 2.2/4.1)
# --------------------------------------------------------------------------

_ROUTING_RULE_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "description",
    "condition",
    "target_path",
    "enabled",
    "priority",
    "condition_version",
    "seeded",
    "created_at",
    "updated_at",
    "created_by",
    "updated_by",
)
_INSERT_ROUTING_RULE = (
    "INSERT INTO intake_routing_rule "
    "(id, name, description, condition, target_path, enabled, priority, "
    "condition_version, seeded, created_at, updated_at, created_by, updated_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_ROUTING_RULE_BY_ID = select_from(
    _ROUTING_RULE_COLUMNS, "intake_routing_rule", where=("id = %s",)
)
#: Fixed condition literals for the collection filters (values are parameters).
_ROUTING_RULE_CONDITIONS: dict[str, str] = {
    "enabled": "enabled = %s",
    "target_path": "target_path = %s",
}
_ROUTING_RULE_CONDITION_ORDER: tuple[str, ...] = ("enabled", "target_path")
#: Shared evaluation-order terms for both rule collections (priority, then age).
_RULE_ORDER_BY: tuple[str, ...] = ("priority ASC", "created_at ASC")
_SELECT_ALL_PRIORITIES = "SELECT priority FROM intake_routing_rule"

_CONTRACTED_VALUE_RULE_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "description",
    "ordered_value",
    "contracted_value",
    "comparison",
    "enabled",
    "priority",
    "seeded",
    "created_at",
    "updated_at",
    "created_by",
    "updated_by",
)
_INSERT_CONTRACTED_VALUE_RULE = (
    "INSERT INTO contracted_value_validation_rule "
    "(id, name, description, ordered_value, contracted_value, comparison, "
    "enabled, priority, seeded, created_at, updated_at, created_by, updated_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_CONTRACTED_VALUE_RULE_BY_ID = select_from(
    _CONTRACTED_VALUE_RULE_COLUMNS,
    "contracted_value_validation_rule",
    where=("id = %s",),
)
_CONTRACTED_VALUE_RULE_CONDITIONS: dict[str, str] = {"enabled": "enabled = %s"}
_CONTRACTED_VALUE_RULE_CONDITION_ORDER: tuple[str, ...] = ("enabled",)
_SELECT_ALL_CONTRACTED_VALUE_PRIORITIES = (
    "SELECT priority FROM contracted_value_validation_rule"
)

#: The patchable columns of each rule table (the closed patchable allowlist;
#: the ``SET`` clause is built from these **fixed** dicts — identifiers are
#: module constants, values are parameters).
_ROUTING_RULE_PATCHABLE: dict[str, str] = {
    "name": "name = %s",
    "description": "description = %s",
    "condition": "condition = %s",
    "target_path": "target_path = %s",
    "enabled": "enabled = %s",
    "priority": "priority = %s",
}
_ROUTING_RULE_PATCH_ORDER: tuple[str, ...] = (
    "name",
    "description",
    "condition",
    "target_path",
    "enabled",
    "priority",
)
_CONTRACTED_VALUE_RULE_PATCHABLE: dict[str, str] = {
    "name": "name = %s",
    "description": "description = %s",
    "ordered_value": "ordered_value = %s",
    "contracted_value": "contracted_value = %s",
    "comparison": "comparison = %s",
    "enabled": "enabled = %s",
    "priority": "priority = %s",
}
_CONTRACTED_VALUE_RULE_PATCH_ORDER: tuple[str, ...] = (
    "name",
    "description",
    "ordered_value",
    "contracted_value",
    "comparison",
    "enabled",
    "priority",
)


def _routing_rule_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "name": str(row[1]),
        "description": row[2],
        "condition": row[3] if isinstance(row[3], list) else [],
        "target_path": str(row[4]),
        "enabled": bool(row[5]),
        "priority": int(row[6]),
        "condition_version": str(row[7]),
        "seeded": bool(row[8]),
        "created_at": _iso(row[9]),
        "updated_at": _iso(row[10]),
        "created_by": row[11],
        "updated_by": row[12],
    }


def _contracted_value_rule_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "name": str(row[1]),
        "description": row[2],
        "ordered_value": row[3] if isinstance(row[3], dict) else {},
        "contracted_value": row[4] if isinstance(row[4], dict) else {},
        "comparison": str(row[5]),
        "enabled": bool(row[6]),
        "priority": int(row[7]),
        "seeded": bool(row[8]),
        "created_at": _iso(row[9]),
        "updated_at": _iso(row[10]),
        "created_by": row[11],
        "updated_by": row[12],
    }


def _select_rules(
    conn: Executor,
    *,
    table: str,
    columns: tuple[str, ...],
    conditions: dict[str, str],
    condition_order: tuple[str, ...],
    values: dict[str, Any],
    order_by: tuple[str, ...],
    limit: int | None,
    offset: int | None,
    row_mapper: Any,
) -> list[dict[str, Any]]:
    """The rule rows matching the fixed conditions — **no COUNT** (the
    fixed-condition pattern, every value a bound parameter). RC-IA-6: the
    per-submission active-rule reads use this directly, so the intake path no
    longer runs a discarded ``COUNT(*)`` round-trip."""
    applied = [conditions[key] for key in condition_order if key in values]
    params: tuple[Any, ...] = tuple(
        values[key] for key in condition_order if key in values
    )
    sql = select_from(
        columns,
        table,
        where=applied,
        order_by=order_by,
        limit_offset=limit is not None,
    )
    tail: tuple[Any, ...] = ()
    if limit is not None:
        tail = (limit, offset if offset is not None else 0)
    rows = _rows_of(conn.execute(sql, params + tail))
    return [row_mapper(row) for row in rows]


def _list_rules(
    conn: Executor,
    *,
    table: str,
    columns: tuple[str, ...],
    conditions: dict[str, str],
    condition_order: tuple[str, ...],
    values: dict[str, Any],
    order_by: tuple[str, ...],
    limit: int | None,
    offset: int | None,
    row_mapper: Any,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of a rule collection plus the total count (the fixed-condition
    pattern — every value a bound parameter)."""
    applied = [conditions[key] for key in condition_order if key in values]
    params: tuple[Any, ...] = tuple(
        values[key] for key in condition_order if key in values
    )
    count_rows = _rows_of(conn.execute(count_from(table, where=applied), params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _select_rules(
        conn,
        table=table,
        columns=columns,
        conditions=conditions,
        condition_order=condition_order,
        values=values,
        order_by=order_by,
        limit=limit,
        offset=offset,
        row_mapper=row_mapper,
    )
    return total, rows


def list_routing_rules(
    conn: Executor,
    *,
    enabled: bool | None,
    target_path: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the routing-rule collection in stored evaluation order
    (``priority`` ASC, ties by ``created_at``) plus the total count."""
    values: dict[str, Any] = {}
    if enabled is not None:
        values["enabled"] = enabled
    if target_path is not None:
        values["target_path"] = target_path
    return _list_rules(
        conn,
        table="intake_routing_rule",
        columns=_ROUTING_RULE_COLUMNS,
        conditions=_ROUTING_RULE_CONDITIONS,
        condition_order=_ROUTING_RULE_CONDITION_ORDER,
        values=values,
        order_by=_RULE_ORDER_BY,
        limit=limit,
        offset=offset,
        row_mapper=_routing_rule_from_row,
    )


def list_active_routing_rules(conn: Executor) -> list[dict[str, Any]]:
    """The enabled routing rules in stored evaluation order — the per-
    submission routing read (the async index backs it). RC-IA-6: a single
    SELECT via ``_select_rules`` — no discarded ``COUNT(*)`` round-trip on the
    hot intake path."""
    return _select_rules(
        conn,
        table="intake_routing_rule",
        columns=_ROUTING_RULE_COLUMNS,
        conditions=_ROUTING_RULE_CONDITIONS,
        condition_order=_ROUTING_RULE_CONDITION_ORDER,
        values={"enabled": True},
        order_by=_RULE_ORDER_BY,
        limit=None,
        offset=None,
        row_mapper=_routing_rule_from_row,
    )


def load_routing_rule(conn: Executor, rule_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_ROUTING_RULE_BY_ID, (rule_id,)))
    return _routing_rule_from_row(rows[0]) if rows else None


def max_routing_priority(conn: Executor) -> int:
    """The current maximum priority (a created rule without one is appended
    after it; 0 when the table is empty — priorities are ≥ 0)."""
    rows = _rows_of(conn.execute(_SELECT_ALL_PRIORITIES))
    priorities = [int(row[0]) for row in rows]
    return max(priorities) if priorities else 0


def insert_routing_rule(
    conn: Executor,
    *,
    name: str,
    description: str | None,
    condition: list[dict[str, Any]],
    target_path: str,
    enabled: bool,
    priority: int,
    created_by: str | None,
) -> str:
    """Insert a routing rule (the caller validated the closed payload and the
    vocabulary); return its id."""
    rule_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    conn.execute(
        _INSERT_ROUTING_RULE,
        (
            rule_id,
            name,
            description,
            json.dumps(condition),
            target_path,
            enabled,
            priority,
            "1.0",
            False,
            now,
            now,
            created_by,
            created_by,
        ),
    )
    return rule_id


def update_routing_rule(
    conn: Executor,
    rule_id: str,
    *,
    typed: dict[str, Any],
    updated_by: str | None,
) -> None:
    """Apply a merge-patch edit to a routing rule (the caller validated the
    closed allowlist and the save-time validation)."""
    sets: list[str] = []
    params: list[Any] = []
    for key in _ROUTING_RULE_PATCH_ORDER:
        if key in typed:
            value = typed[key]
            sets.append(_ROUTING_RULE_PATCHABLE[key])
            params.append(json.dumps(value) if key == "condition" else value)
    sets.append("updated_at = %s")
    params.append(datetime.now(UTC))
    sets.append("updated_by = %s")
    params.append(updated_by)
    sql = update_from(
        "intake_routing_rule",
        set_fragments=sets,
        where=("id = %s",),
    )
    conn.execute(sql, tuple(params) + (rule_id,))


def list_contracted_value_rules(
    conn: Executor,
    *,
    enabled: bool | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the contracted-value-rule collection in stored evaluation
    order plus the total count."""
    values: dict[str, Any] = {}
    if enabled is not None:
        values["enabled"] = enabled
    return _list_rules(
        conn,
        table="contracted_value_validation_rule",
        columns=_CONTRACTED_VALUE_RULE_COLUMNS,
        conditions=_CONTRACTED_VALUE_RULE_CONDITIONS,
        condition_order=_CONTRACTED_VALUE_RULE_CONDITION_ORDER,
        values=values,
        order_by=_RULE_ORDER_BY,
        limit=limit,
        offset=offset,
        row_mapper=_contracted_value_rule_from_row,
    )


def list_active_contracted_value_rules(conn: Executor) -> list[dict[str, Any]]:
    """The enabled contracted-value rules in stored evaluation order — the
    per-submission validation read. RC-IA-6: a single SELECT via
    ``_select_rules`` — no discarded ``COUNT(*)`` round-trip on the hot
    intake path."""
    return _select_rules(
        conn,
        table="contracted_value_validation_rule",
        columns=_CONTRACTED_VALUE_RULE_COLUMNS,
        conditions=_CONTRACTED_VALUE_RULE_CONDITIONS,
        condition_order=_CONTRACTED_VALUE_RULE_CONDITION_ORDER,
        values={"enabled": True},
        order_by=_RULE_ORDER_BY,
        limit=None,
        offset=None,
        row_mapper=_contracted_value_rule_from_row,
    )


def load_contracted_value_rule(conn: Executor, rule_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_CONTRACTED_VALUE_RULE_BY_ID, (rule_id,)))
    return _contracted_value_rule_from_row(rows[0]) if rows else None


def max_contracted_value_priority(conn: Executor) -> int:
    rows = _rows_of(conn.execute(_SELECT_ALL_CONTRACTED_VALUE_PRIORITIES))
    priorities = [int(row[0]) for row in rows]
    return max(priorities) if priorities else 0


def insert_contracted_value_rule(
    conn: Executor,
    *,
    name: str,
    description: str | None,
    ordered_value: dict[str, Any],
    contracted_value: dict[str, Any],
    comparison: str,
    enabled: bool,
    priority: int,
    created_by: str | None,
) -> str:
    """Insert a contracted-value validation rule (the caller validated the
    closed payload and the selectors); return its id."""
    rule_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    conn.execute(
        _INSERT_CONTRACTED_VALUE_RULE,
        (
            rule_id,
            name,
            description,
            json.dumps(ordered_value),
            json.dumps(contracted_value),
            comparison,
            enabled,
            priority,
            False,
            now,
            now,
            created_by,
            created_by,
        ),
    )
    return rule_id


def update_contracted_value_rule(
    conn: Executor,
    rule_id: str,
    *,
    typed: dict[str, Any],
    updated_by: str | None,
) -> None:
    """Apply a merge-patch edit to a contracted-value validation rule."""
    sets: list[str] = []
    params: list[Any] = []
    for key in _CONTRACTED_VALUE_RULE_PATCH_ORDER:
        if key in typed:
            value = typed[key]
            sets.append(_CONTRACTED_VALUE_RULE_PATCHABLE[key])
            if key in ("ordered_value", "contracted_value"):
                params.append(json.dumps(value))
            else:
                params.append(value)
    sets.append("updated_at = %s")
    params.append(datetime.now(UTC))
    sets.append("updated_by = %s")
    params.append(updated_by)
    sql = update_from(
        "contracted_value_validation_rule",
        set_fragments=sets,
        where=("id = %s",),
    )
    conn.execute(sql, tuple(params) + (rule_id,))


# --------------------------------------------------------------------------
# Audit-history queries (add-entity-audit-trail — the read surface)
# --------------------------------------------------------------------------
# Fixed condition literals per filter (the values are always parameters);
# ``fields=`` is a post-query projection in the read handler, never a SQL
# fragment. The ``(entity_type, entity_id, recorded_at)`` ASYNC index serves
# the entity + time-window query; ``action``/``actor_id``/``actor_type`` are
# predicates over that scan (fine at showcase volumes).

_AUDIT_COLUMNS: tuple[str, ...] = (
    "id",
    "entity_type",
    "entity_id",
    "order_id",
    "action",
    "actor_id",
    "actor_type",
    "correlation_id",
    "old_values",
    "new_values",
    "context",
    "recorded_at",
)
_AUDIT_LIST_CONDITIONS: dict[str, str] = {
    "entity_id": "entity_id = %s",
    "entity_type": "entity_type = %s",
    "action": "action = %s",
    "actor_id": "actor_id = %s",
    "actor_type": "actor_type = %s",
    "recorded_at_from": "recorded_at >= %s",
    "recorded_at_to": "recorded_at <= %s",
}
_AUDIT_LIST_CONDITION_ORDER: tuple[str, ...] = (
    "entity_id",
    "entity_type",
    "action",
    "actor_id",
    "actor_type",
    "recorded_at_from",
    "recorded_at_to",
)
_AUDIT_LIST_ORDER_BY: tuple[str, ...] = ("recorded_at DESC",)
_SELECT_ITEM_KEY_EXISTS = "SELECT 1 FROM product_order_item WHERE item_key = %s LIMIT 1"


def _audit_rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _audit_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map an ``audit_record`` row (add-entity-audit-trail). ``order_id`` is
    nullable; the value maps are jsonb (dicts)."""
    return {
        "id": str(row[0]),
        "entity_type": str(row[1]),
        "entity_id": str(row[2]),
        "order_id": str(row[3]) if row[3] is not None else None,
        "action": str(row[4]),
        "actor_id": str(row[5]),
        "actor_type": str(row[6]),
        "correlation_id": str(row[7]),
        "old_values": row[8] if isinstance(row[8], dict) else {},
        "new_values": row[9] if isinstance(row[9], dict) else {},
        "context": row[10] if isinstance(row[10], dict) else {},
        "recorded_at": _iso(row[11]),
    }


def list_audit_records(
    conn: Executor,
    *,
    entity_id: str | None = None,
    entity_type: str | None = None,
    action: str | None = None,
    actor_id: str | None = None,
    actor_type: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the audit trail (``recorded_at`` descending) plus the total
    count (add-entity-audit-trail — the read surface)."""
    active = [
        key
        for key in _AUDIT_LIST_CONDITION_ORDER
        if {
            "entity_id": entity_id,
            "entity_type": entity_type,
            "action": action,
            "actor_id": actor_id,
            "actor_type": actor_type,
            "recorded_at_from": created_from,
            "recorded_at_to": created_to,
        }[key]
        is not None
    ]
    values = {
        "entity_id": entity_id,
        "entity_type": entity_type,
        "action": action,
        "actor_id": actor_id,
        "actor_type": actor_type,
        "recorded_at_from": created_from,
        "recorded_at_to": created_to,
    }
    where_parts = [_AUDIT_LIST_CONDITIONS[key] for key in active]
    params: tuple[Any, ...] = tuple(values[key] for key in active)

    count_rows = _audit_rows_of(
        conn.execute(count_from("audit_record", where=where_parts), params)
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _audit_rows_of(
        conn.execute(
            select_from(
                _AUDIT_COLUMNS,
                "audit_record",
                where=where_parts,
                order_by=_AUDIT_LIST_ORDER_BY,
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_audit_from_row(row) for row in rows]


def audit_entity_exists(conn: Executor, entity_id: str) -> bool:
    """The product-ordering entity-existence check (design › Handlers): the
    ``entityId`` resolves to a ``product_order`` row (by uuid **or**
    ``external_id``), a ``product_order_item`` row (by ``item_key``), or
    **≥ 1 ``audit_record`` row** for the entity (the reject-only case — an
    intake-rejected order is audited but never stored, so its trail must still
    be reachable). Runs **after** authorization, so it leaks nothing to a
    caller without the read gate."""
    # product_order by uuid (a non-uuid id can never match the uuid PK).
    try:
        uuid.UUID(entity_id)
        if load_order(conn, entity_id) is not None:
            return True
    except ValueError:
        pass
    # product_order by external_id (the natural key).
    if load_order_by_external_id(conn, entity_id) is not None:
        return True
    # product_order_item by item_key.
    if _audit_rows_of(conn.execute(_SELECT_ITEM_KEY_EXISTS, (entity_id,))):
        return True
    # audit_record (the reject-only case).
    total, _ = list_audit_records(conn, entity_id=entity_id, offset=0, limit=1)
    return total > 0
