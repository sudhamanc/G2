"""Projection list/get handlers (design §1, §5 — task 4.5).

``GET /inventoryProjection`` + ``GET /inventoryProjection/{id}`` with
``orderId``/``orderItemId``/``siteId``/``inventoryType`` filters, paging and
totals headers. The ``''`` site sentinel is surfaced as ``siteId: null`` (the
API's vocabulary — design §1). Reads are auth-only (no Cedar call — D10).
"""

from __future__ import annotations

import uuid
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.db import Executor

from inventory_sync import deps, repository, updates
from inventory_sync.config import API_BASE_PATH, auth_config

__all__ = ["item_handler", "list_handler"]

#: The ``fields=`` allow-list (contract › InventoryProjection — every
#: attribute; an unknown attribute is rejected with a TMF 400).
PROJECTION_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "orderId",
        "orderItemId",
        "siteId",
        "inventoryType",
        "state",
        "lastConfirmedAt",
        "inFlightUpdateId",
        "createdAt",
        "updatedAt",
    }
)

PROJECTION_REQUIRED_FIELDS = (
    "id",
    "href",
    "@type",
    "orderId",
    "orderItemId",
    "inventoryType",
    "state",
    "createdAt",
    "updatedAt",
)


def projection_to_resource(entry: dict[str, Any]) -> dict[str, Any]:
    """The ``InventoryProjection`` resource (the ``''`` site sentinel is
    surfaced as ``siteId: null``)."""
    return {
        "id": entry["id"],
        "href": f"{API_BASE_PATH}/inventoryProjection/{entry['id']}",
        "@type": "InventoryProjection",
        "orderId": entry["order_id"],
        "orderItemId": entry["order_item_id"],
        "siteId": entry["site_id"] if entry["site_id"] else None,
        "inventoryType": entry["inventory_type"],
        "state": entry["state"],
        "lastConfirmedAt": entry.get("last_confirmed_at"),
        "inFlightUpdateId": entry.get("in_flight_update_id"),
        "createdAt": entry.get("created_at"),
        "updatedAt": entry.get("updated_at"),
    }


def _list_core(request: TmfRequest) -> TmfResponse:
    offset, limit = updates.paging(request)
    fields = updates.parse_fields(request)
    for field in fields:
        if field not in PROJECTION_FIELDS_ALLOWLIST:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    inventory_type = request.query.get("inventoryType")
    if inventory_type is not None and inventory_type not in (
        "product",
        "service",
        "resource",
    ):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown inventoryType '{inventory_type}'",
        )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_projections(
            conn,
            order_id=request.query.get("orderId"),
            order_item_id=request.query.get("orderItemId"),
            site_id=request.query.get("siteId"),
            inventory_type=inventory_type,
            offset=offset,
            limit=limit,
        )

    total, entries = db.transaction(work, provider=deps.get_provider())
    resources = [
        updates.select_fields(
            projection_to_resource(entry),
            fields,
            PROJECTION_FIELDS_ALLOWLIST,
            PROJECTION_REQUIRED_FIELDS,
        )
        for entry in entries
    ]
    return TmfResponse(
        200,
        resources,
        headers={
            "X-Total-Count": str(total),
            "X-Result-Count": str(len(resources)),
        },
    )


def _item_core(request: TmfRequest) -> TmfResponse:
    entry_id = updates.path_param(request, "inventoryProjection")
    try:
        uuid.UUID(entry_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None

    def work(conn: Executor) -> Any:
        return repository.load_projection(conn, entry_id)

    entry = db.transaction(work, provider=deps.get_provider())
    if entry is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    fields = updates.parse_fields(request)
    resource = updates.select_fields(
        projection_to_resource(entry),
        fields,
        PROJECTION_FIELDS_ALLOWLIST,
        PROJECTION_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


list_handler = tmf_handler(
    _list_core, handler_name="inventoryProjection.list", auth=auth_config()
)
item_handler = tmf_handler(
    _item_core, handler_name="inventoryProjection.get", auth=auth_config()
)
