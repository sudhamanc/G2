"""Instruction list/get/cancel/retry handlers (design §3.2, §5 — task 4.4).

- ``GET /inventoryUpdate`` — ``offset``/``limit`` paging, totals headers,
  ``fields=`` allow-list as a **post-query projection** (unknown attribute →
  400, never in SQL text — T-7), ``state``/``orderId``/``orderItemId``/
  ``inventoryType`` filters;
- ``GET /inventoryUpdate/{id}`` — unknown → 404;
- ``POST /{id}/cancel`` — guarded ``accepted → cancelled`` + outbox event,
  in-flight cleared, confirmed state unchanged, **no call to the SoT**; from
  ``sent``/``confirmed``/``failed`` → 409 ``PastPointOfNoReturn``; from
  ``cancelled`` → no-op 200;
- ``POST /{id}/retry`` — guarded ``failed → sent`` (attempts reset), same
  inline dispatch path; non-``failed`` → 409 ``StateConflict``.

This module also owns the shared request helpers (path parameters, paging,
``fields=`` selection) and :func:`update_to_resource` — the TMF630 resource
projection every instruction route returns.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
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
from galaxy_common.events import OutboxRow
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize

from inventory_sync import config, deps, dispatch, domain, events, repository
from inventory_sync.config import API_BASE_PATH, auth_config

__all__ = [
    "cancel_handler",
    "item_handler",
    "list_handler",
    "paging",
    "parse_fields",
    "path_param",
    "retry_handler",
    "select_fields",
    "update_to_resource",
]

#: The submitter command's Cedar action (design D10).
SUBMIT_ACTION = "submitInventoryUpdate"
SUBMIT_RESOURCE = "InventoryUpdate"

#: The ``fields=`` allow-list (contract › InventoryUpdate — every attribute;
#: an unknown attribute is rejected with a TMF 400).
UPDATE_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "inventoryType",
        "action",
        "orderId",
        "orderItemId",
        "siteId",
        "inventoryItemId",
        "inventory",
        "state",
        "attempts",
        "assignedSystemId",
        "externalRef",
        "lastError",
        "confirmationId",
        "createdAt",
        "updatedAt",
        "sentAt",
        "confirmedAt",
        "cancelledAt",
    }
)

#: The required properties (contract › InventoryUpdate.required) — a
#: ``fields=`` selection always keeps them.
UPDATE_REQUIRED_FIELDS = (
    "id",
    "href",
    "@type",
    "inventoryType",
    "action",
    "orderId",
    "orderItemId",
    "state",
    "attempts",
    "assignedSystemId",
    "createdAt",
    "updatedAt",
)


# --------------------------------------------------------------------------
# Shared request helpers
# --------------------------------------------------------------------------


def path_param(request: TmfRequest, family: str, position: int = 1) -> str:
    """The path segment after the family segment (robust to the API base
    path — the product-ordering router's pattern)."""
    segments = [segment for segment in request.path.split("/") if segment]
    try:
        family_index = segments.index(family)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    try:
        return segments[family_index + position]
    except IndexError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None


def paging(request: TmfRequest) -> tuple[int, int]:
    """``offset``/``limit`` validation (TMF630 paging; contract bounds)."""
    raw_offset = request.query.get("offset", "0")
    raw_limit = request.query.get("limit", "50")
    try:
        offset = int(raw_offset)
        limit = int(raw_limit)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="offset and limit must be integers",
        ) from None
    if offset < 0:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="offset must be >= 0",
        )
    if limit < 1 or limit > 1000:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="limit must be between 1 and 1000",
        )
    return offset, limit


def parse_fields(request: TmfRequest) -> list[str]:
    raw = request.query.get("fields", "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def select_fields(
    item: dict[str, Any],
    fields: list[str],
    allowlist: frozenset[str],
    required: tuple[str, ...],
) -> dict[str, Any]:
    """Apply ``fields=`` selection; an unknown attribute → TMF 400. The
    schema's ``required`` fields are always kept (a projection can never
    produce a schema-violating body)."""
    if not fields:
        return item
    for field in fields:
        if field not in allowlist:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    selected = {key: value for key, value in item.items() if key in fields}
    for field in required:
        if field in item and field not in selected:
            selected[field] = item[field]
    return selected


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


# --------------------------------------------------------------------------
# The TMF630 resource projection
# --------------------------------------------------------------------------


def update_to_resource(update: dict[str, Any]) -> dict[str, Any]:
    """The ``InventoryUpdate`` resource as returned by every instruction
    route (contract › InventoryUpdate)."""
    resource: dict[str, Any] = {
        "id": update["id"],
        "href": f"{API_BASE_PATH}/inventoryUpdate/{update['id']}",
        "@type": "InventoryUpdate",
        "inventoryType": update["inventory_type"],
        "action": update["action"],
        "orderId": update["order_id"],
        "orderItemId": update["order_item_id"],
        "siteId": update.get("site_id"),
        "state": update["state"],
        "attempts": update["attempts"],
        "assignedSystemId": update["assigned_system_id"],
        "createdAt": update.get("created_at"),
        "updatedAt": update.get("updated_at"),
    }
    payload = update.get("payload")
    if isinstance(payload, dict) and payload.get("inventory") is not None:
        resource["inventory"] = payload["inventory"]
    optional = {
        "inventoryItemId": update.get("inventory_item_id"),
        "externalRef": update.get("external_ref"),
        "lastError": update.get("last_error"),
        "confirmationId": update.get("confirmation_id"),
        "sentAt": update.get("sent_at"),
        "confirmedAt": update.get("confirmed_at"),
        "cancelledAt": update.get("cancelled_at"),
    }
    for key, value in optional.items():
        if value is not None:
            resource[key] = value
    return resource


def _load_or_404(update_id: str) -> dict[str, Any]:
    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_update(conn, update_id)

    update = db.transaction(work, provider=deps.get_provider())
    if update is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return update


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------


def _list_core(request: TmfRequest) -> TmfResponse:
    offset, limit = paging(request)
    fields = parse_fields(request)
    for field in fields:
        if field not in UPDATE_FIELDS_ALLOWLIST:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    state = request.query.get("state")
    if state is not None and state not in domain.STATES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown state '{state}'",
        )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_updates(
            conn,
            state=state,
            order_id=request.query.get("orderId"),
            order_item_id=request.query.get("orderItemId"),
            inventory_type=request.query.get("inventoryType"),
            offset=offset,
            limit=limit,
        )

    total, updates = db.transaction(work, provider=deps.get_provider())
    resources = [
        select_fields(
            update_to_resource(update),
            fields,
            UPDATE_FIELDS_ALLOWLIST,
            UPDATE_REQUIRED_FIELDS,
        )
        for update in updates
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
    update_id = path_param(request, "inventoryUpdate")
    try:
        uuid.UUID(update_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    update = _load_or_404(update_id)
    fields = parse_fields(request)
    resource = select_fields(
        update_to_resource(update),
        fields,
        UPDATE_FIELDS_ALLOWLIST,
        UPDATE_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


def _cancel_core(request: TmfRequest) -> TmfResponse:
    authorize(
        action=SUBMIT_ACTION,
        resource=SUBMIT_RESOURCE,
        resource_id=path_param(request, "inventoryUpdate"),
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    update_id = path_param(request, "inventoryUpdate")
    try:
        uuid.UUID(update_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    update = _load_or_404(update_id)
    correlation_id = _correlation_id()
    cancelled_at = datetime.now(UTC)

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.cancel_accepted(conn, update_id, cancelled_at=cancelled_at)
        if not applied:
            return False, []
        repository.clear_projection_in_flight(conn, update_id)
        row = events.write_state_change_event(
            conn,
            update=update,
            state=domain.CANCELLED,
            correlation_id=correlation_id,
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    outcome = domain.cancel_outcome(str(update["state"]), applied)
    if outcome is not None:
        raise outcome
    events.publish_rows(rows, provider=deps.get_provider())
    # No call is made to the source of truth (the spec's scenario); the
    # projection's confirmed state is unchanged (the in-flight ref cleared).
    fresh = _load_or_404(update_id)
    return TmfResponse(200, update_to_resource(fresh))


def _retry_core(request: TmfRequest) -> TmfResponse:
    authorize(
        action=SUBMIT_ACTION,
        resource=SUBMIT_RESOURCE,
        resource_id=path_param(request, "inventoryUpdate"),
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    update_id = path_param(request, "inventoryUpdate")
    try:
        uuid.UUID(update_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    update = _load_or_404(update_id)
    correlation_id = _correlation_id()
    policy = config.retry_config()
    now = datetime.now(UTC)

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.retry_failed_to_sent(
            conn,
            update_id,
            sent_at=now,
            confirm_by=now + timedelta(seconds=policy.confirmation_timeout_s),
        )
        if not applied:
            return False, []
        # The event is built from the COMMITTED row (REV-IS-2): the retry
        # resets attempts to 0 and clears lastError — the in-hand dict is
        # the pre-retry snapshot (stale attempts). Reload in-transaction.
        committed = repository.load_update(conn, update_id) or update
        row = events.write_state_change_event(
            conn,
            update=committed,
            state=domain.SENT,
            correlation_id=correlation_id,
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    outcome = domain.retry_outcome(str(update["state"]), applied)
    if outcome is not None:
        raise outcome
    events.publish_rows(rows, provider=deps.get_provider())

    # The same inline dispatch path: re-sent with the SAME idempotency key —
    # the source of truth applies it exactly once. On confirmation the open
    # fallout item is resolved in the confirmation transaction.
    fresh = _load_or_404(update_id)
    try:
        result = dispatch.dispatch_update(fresh, correlation_id=correlation_id)
    except Exception as exc:  # noqa: BLE001 — a seam failure is a retryable
        # dispatch failure (the sweeper re-dispatches); the retry itself
        # committed.
        from inventory_sync.hub_adapter import ConnectorError, ConnectorResult

        result = ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=True,
                code="seam-error",
                message=f"hub seam call failed: {type(exc).__name__}",
            ),
        )
    dispatch.apply_dispatch_result(fresh, result, correlation_id=correlation_id)

    final = _load_or_404(update_id)
    return TmfResponse(200, update_to_resource(final))


list_handler = tmf_handler(
    _list_core, handler_name="inventoryUpdate.list", auth=auth_config()
)
item_handler = tmf_handler(
    _item_core, handler_name="inventoryUpdate.get", auth=auth_config()
)
cancel_handler = tmf_handler(
    _cancel_core,
    idempotency=IdempotencySpec(required=False),
    handler_name="inventoryUpdate.cancel",
    auth=auth_config(),
)
retry_handler = tmf_handler(
    _retry_core,
    idempotency=IdempotencySpec(required=False),
    handler_name="inventoryUpdate.retry",
    auth=auth_config(),
)
