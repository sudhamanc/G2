"""Fallout list/get handlers (design §1, §5 — task 4.5).

``GET /billingFallout`` + ``GET /billingFallout/{id}`` with
``state``/``orderId``/``orderItemId``/``instructionId`` filters, paging and
totals headers — the ops queue of exhausted billing instructions, naming the
order item, the instruction, the target system and the reason. Reads are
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

from billing_bridge import deps, instructions, repository
from billing_bridge.config import API_BASE_PATH, auth_config

__all__ = ["fallout_to_resource", "item_handler", "list_handler"]

#: The ``fields=`` allow-list (contract › BillingFallout — every attribute;
#: an unknown attribute is rejected with a TMF 400).
FALLOUT_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "instructionId",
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
    "instructionId",
    "orderId",
    "orderItemId",
    "systemId",
    "reason",
    "state",
    "createdAt",
)


def fallout_to_resource(item: dict[str, Any]) -> dict[str, Any]:
    """The ``BillingFallout`` resource."""
    return {
        "id": item["id"],
        "href": f"{API_BASE_PATH}/billingFallout/{item['id']}",
        "@type": "BillingFallout",
        "instructionId": item["instruction_id"],
        "orderId": item["order_id"],
        "orderItemId": item["order_item_id"],
        "systemId": item["system_id"],
        "reason": item["reason"],
        "state": item["state"],
        "createdAt": item.get("created_at"),
        "resolvedAt": item.get("resolved_at"),
    }


def _list_core(request: TmfRequest) -> TmfResponse:
    offset, limit = instructions.paging(request)
    fields = instructions.parse_fields(request)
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
    # BB-02: the id filters are contract minLength-1 — a present-but-empty
    # value is a 400, not a silent 200 empty page.
    order_id = instructions.query_filter(request, "orderId")
    order_item_id = instructions.query_filter(request, "orderItemId")
    instruction_id = instructions.query_filter(request, "instructionId")

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_fallout(
            conn,
            state=state,
            order_id=order_id,
            order_item_id=order_item_id,
            instruction_id=instruction_id,
            offset=offset,
            limit=limit,
        )

    total, items = db.transaction(work, provider=deps.get_provider())
    resources = [
        instructions.select_fields(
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
    fallout_id = instructions.path_param(request, "billingFallout")
    try:
        uuid.UUID(fallout_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None

    def work(conn: Executor) -> Any:
        return repository.load_fallout(conn, fallout_id)

    item = db.transaction(work, provider=deps.get_provider())
    if item is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    fields = instructions.parse_fields(request)
    resource = instructions.select_fields(
        fallout_to_resource(item),
        fields,
        FALLOUT_FIELDS_ALLOWLIST,
        FALLOUT_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


list_handler = tmf_handler(
    _list_core, handler_name="billingFallout.list", auth=auth_config()
)
item_handler = tmf_handler(
    _item_core, handler_name="billingFallout.get", auth=auth_config()
)
