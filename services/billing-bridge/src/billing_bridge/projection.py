"""Billing-state projection list/get handlers (design §1, §5 — task 4.5).

``GET /billingState`` + ``GET /billingState/{id}`` with
``orderId``/``orderItemId``/``billingAccountId``/``state`` filters, paging and
totals headers. The entry is the local read model of **confirmed** billing
state (grain: order id × order item id); a charge-stop in flight keeps the
state ``active`` and is visible as ``inFlightInstruction``. Reads are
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

__all__ = ["item_handler", "list_handler", "state_to_resource"]

#: The ``fields=`` allow-list (contract › BillingState — every attribute;
#: an unknown attribute is rejected with a TMF 400).
STATE_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "orderId",
        "orderItemId",
        "billingAccountId",
        "state",
        "lastTransitionAt",
        "externalChargeRef",
        "inFlightInstruction",
        "createdAt",
        "updatedAt",
    }
)

STATE_REQUIRED_FIELDS = (
    "id",
    "href",
    "@type",
    "orderId",
    "orderItemId",
    "billingAccountId",
    "state",
    "lastTransitionAt",
)

#: The billing-state values (contract › BillingStateValue).
STATE_VALUES = frozenset({"not-billable", "pending", "active", "stopped", "failed"})


def state_to_resource(
    entry: dict[str, Any], *, in_flight: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The ``BillingState`` resource (contract › BillingState).
    ``in_flight`` is the in-flight instruction's ``{id, kind, state}`` when
    one is set (loaded by the callers)."""
    resource: dict[str, Any] = {
        "id": entry["id"],
        "href": f"{API_BASE_PATH}/billingState/{entry['id']}",
        "@type": "BillingState",
        "orderId": entry["order_id"],
        "orderItemId": entry["order_item_id"],
        "billingAccountId": entry["billing_account_id"],
        "state": entry["state"],
        "lastTransitionAt": entry.get("last_transition_at"),
        "createdAt": entry.get("created_at"),
        "updatedAt": entry.get("updated_at"),
    }
    if entry.get("external_charge_ref"):
        resource["externalChargeRef"] = entry["external_charge_ref"]
    if in_flight is not None:
        resource["inFlightInstruction"] = in_flight
    return resource


def _in_flight_resource(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The in-flight instruction's ``{id, kind, state}`` (contract ›
    BillingState.inFlightInstruction), loaded from the instruction table."""
    in_flight_id = entry.get("in_flight_instruction_id")
    if not in_flight_id:
        return None

    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_instruction(conn, str(in_flight_id))

    instruction = db.transaction(work, provider=deps.get_provider())
    if instruction is None:
        return None
    return {
        "id": str(instruction["id"]),
        "kind": instruction["kind"],
        "state": instruction["state"],
    }


def _list_core(request: TmfRequest) -> TmfResponse:
    offset, limit = instructions.paging(request)
    fields = instructions.parse_fields(request)
    for field in fields:
        if field not in STATE_FIELDS_ALLOWLIST:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    state = request.query.get("state")
    if state is not None and state not in STATE_VALUES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown state '{state}'",
        )
    # BB-02: the id filters are contract minLength-1 — a present-but-empty
    # value is a 400, not a silent 200 empty page.
    order_id = instructions.query_filter(request, "orderId")
    order_item_id = instructions.query_filter(request, "orderItemId")
    billing_account_id = instructions.query_filter(request, "billingAccountId")

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_states(
            conn,
            order_id=order_id,
            order_item_id=order_item_id,
            billing_account_id=billing_account_id,
            state=state,
            offset=offset,
            limit=limit,
        )

    total, entries = db.transaction(work, provider=deps.get_provider())
    resources = [
        instructions.select_fields(
            state_to_resource(entry, in_flight=_in_flight_resource(entry)),
            fields,
            STATE_FIELDS_ALLOWLIST,
            STATE_REQUIRED_FIELDS,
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
    entry_id = instructions.path_param(request, "billingState")
    try:
        uuid.UUID(entry_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None

    def work(conn: Executor) -> Any:
        return repository.load_state(conn, entry_id)

    entry = db.transaction(work, provider=deps.get_provider())
    if entry is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    fields = instructions.parse_fields(request)
    resource = instructions.select_fields(
        state_to_resource(entry, in_flight=_in_flight_resource(entry)),
        fields,
        STATE_FIELDS_ALLOWLIST,
        STATE_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


list_handler = tmf_handler(
    _list_core, handler_name="billingState.list", auth=auth_config()
)
item_handler = tmf_handler(
    _item_core, handler_name="billingState.get", auth=auth_config()
)
