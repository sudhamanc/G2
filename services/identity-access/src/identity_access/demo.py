"""``demoCustomer`` / ``demoCustomerRecord`` handlers (task 4.6).

The customer-scoped demonstration collection and its registry. Two-layer IDOR
control (threat model T-10):

- **Collection queries** are decided once (``readDemoCollection``) and then
  **row-filtered in the handler** on the typed ``customer_key`` column: a PM
  (a non-admin user) sees only items of assigned customers; admins and M2M
  clients see all. A PM filtering by an **unassigned** customer is rejected
  with a TMF-shaped 403.
- **Direct item requests** are decided per item (``readDemoRecord``) with the
  item's customer as ``targetCustomer`` in the Cedar context; an unassigned PM
  gets a 403 with **no item data**.

``demoCustomer`` is the seeded registry (it validates assignment targets); it
is decided by ``readDemoCollection`` and is not row-filtered (it is not
customer-scoped data).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.db import _rows_of
from galaxy_common.policy import authorize

from identity_access import deps
from identity_access.config import auth_config
from identity_access.tmf_helpers import (
    apply_fields,
    apply_fields_one,
    page_headers,
    parse_paging,
    path_id,
    resource,
    uuid_or_404,
)

__all__ = ["demo_customer_business", "demo_customer_record_business", "handler"]

_READ_DEMO_COLLECTION = "readDemoCollection"
_READ_DEMO_RECORD = "readDemoRecord"
_DEMO_COLLECTION = "DemoCollection"
_DEMO_RECORD = "DemoRecord"

_SELECT_CUSTOMER = "SELECT id, customer_key, name FROM identity_demo_customer"
_SELECT_ALL_CUSTOMERS = _SELECT_CUSTOMER
_SELECT_CUSTOMER_BY_ID = _SELECT_CUSTOMER + " WHERE id = %s"

_SELECT_RECORD = "SELECT id, customer_key, title, payload, created_at FROM identity_demo_customer_record"
_SELECT_ALL_RECORDS = _SELECT_RECORD
_SELECT_RECORD_BY_ID = _SELECT_RECORD + " WHERE id = %s"
_SELECT_ASSIGNMENTS = (
    "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s"
)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_customer(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource("DemoCustomer", str(row[0]), customerKey=row[1], name=row[2])


def _row_to_record(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource(
        "DemoCustomerRecord",
        str(row[0]),
        customer={"id": str(row[1])},
        title=row[2],
        payload=row[3],
        createdAt=_iso(row[4]),
    )


def _assigned_customers(user_sub: str) -> list[str]:
    def work(conn: Any) -> list[str]:
        rows = _rows_of(conn.execute(_SELECT_ASSIGNMENTS, (user_sub,)))
        return [str(row[0]) for row in rows]

    return db.transaction(work, provider=deps.get_provider())


def _row_filter_applies() -> bool:
    """True for a non-admin **user** principal (a PM); admins and M2M see all."""
    caller = current_caller()
    if caller is None:
        return True  # defensive: fail closed (filter to nothing)
    if caller.kind == "client":
        return False  # M2M sees all (demo-scope grant, recorded for review)
    return "admin" not in caller.roles


# --------------------------------------------------------------------------
# demoCustomer (registry)
# --------------------------------------------------------------------------


def list_demo_customer(request: TmfRequest) -> TmfResponse:
    authorize(
        action=_READ_DEMO_COLLECTION,
        resource=_DEMO_COLLECTION,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    offset, limit = parse_paging(request)

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ALL_CUSTOMERS))

    rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_customer(row) for row in rows]
    total = len(items)
    page = items[offset : offset + limit]
    return TmfResponse(
        200, apply_fields(page, request), headers=page_headers(total, len(page))
    )


def get_demo_customer(request: TmfRequest) -> TmfResponse:
    authorize(
        action=_READ_DEMO_COLLECTION,
        resource=_DEMO_COLLECTION,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    customer_id = uuid_or_404(path_id(request, "demoCustomer"))

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_CUSTOMER_BY_ID, (customer_id,)))

    rows = db.transaction(work, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_customer(rows[0]), request))


# --------------------------------------------------------------------------
# demoCustomerRecord (customer-scoped collection)
# --------------------------------------------------------------------------


def list_demo_customer_record(request: TmfRequest) -> TmfResponse:
    authorize(
        action=_READ_DEMO_COLLECTION,
        resource=_DEMO_COLLECTION,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    offset, limit = parse_paging(request)
    customer_filter = request.query.get("customer")

    def work(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_ALL_RECORDS))

    rows = db.transaction(work, provider=deps.get_provider())
    items = [_row_to_record(row) for row in rows]

    caller = current_caller()
    if _row_filter_applies():
        assigned = _assigned_customers(caller.subject if caller else "")
        if customer_filter is not None and customer_filter not in assigned:
            # A PM filtering by an unassigned customer is rejected (T-10).
            raise TmfApiError(TmfErrorKind.AUTHORIZATION)
        items = [item for item in items if item["customer"]["id"] in assigned]
    if customer_filter is not None and not _row_filter_applies():
        items = [item for item in items if item["customer"]["id"] == customer_filter]

    total = len(items)
    page = items[offset : offset + limit]
    return TmfResponse(
        200, apply_fields(page, request), headers=page_headers(total, len(page))
    )


def get_demo_customer_record(request: TmfRequest) -> TmfResponse:
    record_id = uuid_or_404(path_id(request, "demoCustomerRecord"))

    def load(conn: Any) -> list[tuple[Any, ...]]:
        return _rows_of(conn.execute(_SELECT_RECORD_BY_ID, (record_id,)))

    rows = db.transaction(load, provider=deps.get_provider())
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    customer_key = str(rows[0][1])

    # Per-item decision with the item's customer as targetCustomer (T-10).
    authorize(
        action=_READ_DEMO_RECORD,
        resource=_DEMO_RECORD,
        resource_id=str(record_id),
        target_customer=customer_key,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return TmfResponse(200, apply_fields_one(_row_to_record(rows[0]), request))


def demo_customer_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/demoCustomer`` request (reads only)."""
    if request.method.upper() == "GET":
        return (
            get_demo_customer(request)
            if path_id(request, "demoCustomer")
            else list_demo_customer(request)
        )
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


def demo_customer_record_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/demoCustomerRecord`` request (reads only)."""
    if request.method.upper() == "GET":
        return (
            get_demo_customer_record(request)
            if path_id(request, "demoCustomerRecord")
            else list_demo_customer_record(request)
        )
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# Two resources share this module; each is its own Lambda entrypoint.
handler = tmf_handler(
    demo_customer_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="demoCustomer",
    auth=auth_config(),
)
demo_customer_record_handler = tmf_handler(
    demo_customer_record_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="demoCustomerRecord",
    auth=auth_config(),
)
