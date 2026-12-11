"""Fallout list/get handlers (design §1, §5 — task 4.5).

``GET /inventoryFallout`` + ``GET /inventoryFallout/{id}`` with
``state``/``orderId``/``orderItemId``/``systemId`` filters, paging and totals
headers — the ops queue of updates whose retry policy is exhausted. Reads are
auth-only (no Cedar call — D10).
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

#: The ``fields=`` allow-list (contract › InventoryFallout — every attribute;
#: an unknown attribute is rejected with a TMF 400).
FALLOUT_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "updateId",
        "orderId",
        "orderItemId",
        "systemId",
        "reason",
        "state",
        "createdAt",
        "resolvedAt",
    }
)

FALLOUT_REQUIRED_FIELDS = (
    "id",
    "href",
    "@type",
    "updateId",
    "orderItemId",
    "systemId",
    "reason",
    "state",
    "createdAt",
)


def fallout_to_resource(item: dict[str, Any]) -> dict[str, Any]:
    """The ``InventoryFallout`` resource."""
    return {
        "id": item["id"],
        "href": f"{API_BASE_PATH}/inventoryFallout/{item['id']}",
        "@type": "InventoryFallout",
        "updateId": item["update_id"],
        "orderId": item.get("order_id"),
        "orderItemId": item["order_item_id"],
        "systemId": item["system_id"],
        "reason": item["reason"],
        "state": item["state"],
        "createdAt": item.get("created_at"),
        "resolvedAt": item.get("resolved_at"),
    }


def _list_core(request: TmfRequest) -> TmfResponse:
    offset, limit = updates.paging(request)
    fields = updates.parse_fields(request)
    for field in fields:
        if field not in FALLOUT_FIELDS_ALLOWLIST:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    state = request.query.get("state")
    if state is not None and state not in ("open", "resolved"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown fallout state '{state}'",
        )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_fallout(
            conn,
            state=state,
            order_id=request.query.get("orderId"),
            order_item_id=request.query.get("orderItemId"),
            system_id=request.query.get("systemId"),
            offset=offset,
            limit=limit,
        )

    total, items = db.transaction(work, provider=deps.get_provider())
    resources = [
        updates.select_fields(
            fallout_to_resource(item),
            fields,
            FALLOUT_FIELDS_ALLOWLIST,
            FALLOUT_REQUIRED_FIELDS,
        )
        for item in items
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
    fallout_id = updates.path_param(request, "inventoryFallout")
    try:
        uuid.UUID(fallout_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None

    def work(conn: Executor) -> Any:
        return repository.load_fallout(conn, fallout_id)

    item = db.transaction(work, provider=deps.get_provider())
    if item is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    fields = updates.parse_fields(request)
    resource = updates.select_fields(
        fallout_to_resource(item),
        fields,
        FALLOUT_FIELDS_ALLOWLIST,
        FALLOUT_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


list_handler = tmf_handler(
    _list_core, handler_name="inventoryFallout.list", auth=auth_config()
)
item_handler = tmf_handler(
    _item_core, handler_name="inventoryFallout.get", auth=auth_config()
)
