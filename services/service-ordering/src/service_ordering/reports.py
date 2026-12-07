"""The status-report, hold and unhold handlers (design §1, §3.2, D9 — task
4.5). Galaxy-extension operations under the TMF641 base path:

- ``report`` — ``POST /serviceOrder/{id}/fulfillmentStatusReport``: the
  signal mapping (domain §3.2), the **per-item** PONR facts (orthogonal to
  the signal, monotonic ``true``-only, ``itemId`` must belong to the service
  order — else 400; a fact never moves a state to ``cancelled`` by itself),
  held → 409, unknown order → 404, ``Idempotency-Key`` required (redelivery
  replays the original result — no second state change, no second event);
- ``hold`` / ``unhold`` — ``POST /serviceOrder/{id}/hold`` / ``.../unhold``:
  dedicated actions, no body, state-guarded (hold only from ``inProgress``,
  unhold only from ``held``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from service_ordering import deps, domain, events, orders, repository
from service_ordering.config import auth_config

__all__ = ["hold_handler", "report_handler", "unhold_handler"]

#: The status-signal enum (contract › FulfillmentStatusReport.signal).
Signal = Literal[
    "firstActivity",
    "workComplete",
    "workFailed",
    "workPartial",
    "informationRequired",
    "informationProvided",
    "orderRejected",
    "workMustStop",
    "assessmentComplete",
    "cancellationConfirmed",
]


class PonrFact(BaseModel):
    """One per-item PONR fact (contract › FulfillmentStatusReport.items[]).

    Closed against ``{itemId, pastPONR, reportedBy, details}``; ``pastPONR``
    is ``true``-only (monotonic — an item once reported past PONR is never
    un-reported by this component).
    """

    model_config = ConfigDict(extra="forbid")

    itemId: str = Field(min_length=1)
    pastPONR: bool
    reportedBy: str | None = None
    details: str | None = None


class FulfillmentStatusReport(BaseModel):
    """The closed report payload (contract › FulfillmentStatusReport)."""

    model_config = ConfigDict(extra="forbid")

    signal: Signal
    items: list[PonrFact] | None = Field(default=None, max_length=100)


def _load_order_or_404(conn: Any, order_id: str) -> dict[str, Any]:
    order = repository.load_service_order(conn, order_id)
    if order is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return order


def _order_id_from_path(request: TmfRequest) -> str:
    order_id = orders.path_id(request, "serviceOrder")
    if order_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return str(uuid.UUID(order_id))
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc


# --------------------------------------------------------------------------
# POST /serviceOrder/{id}/fulfillmentStatusReport
# --------------------------------------------------------------------------


def report_fulfillment_status(request: TmfRequest) -> TmfResponse:
    """Apply one fulfillment status report (design §3.2 — one transaction)."""
    order_id = _order_id_from_path(request)
    orders.authorize_command(resource_id=order_id)

    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    try:
        body = FulfillmentStatusReport.model_validate(request.json)
    except ValidationError as exc:
        raise orders.validation_error(exc) from exc

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> tuple[list[OutboxRow], dict[str, Any]]:
        order = _load_order_or_404(conn, order_id)
        current_state = str(order["state"])
        items = repository.load_items(conn, order_id)
        item_ids = {str(item["id"]) for item in items}

        # PONR facts are validated first (an unknown itemId is a 400 — the
        # contract's 400 case), before any state change.
        facts = body.items or []
        domain.validate_ponr_item_ids([fact.itemId for fact in facts], item_ids)

        rows: list[OutboxRow] = []
        # The signal maps to a state transition (409 when not allowed —
        # including any state-changing report while held).
        target = domain.map_signal(body.signal, current_state)
        repository.update_service_order_state(conn, order_id, target)
        rows.append(
            events.write_state_change_event(
                conn,
                service_order_id=order_id,
                product_order_id=str(order["product_order_id"]),
                state=target,
                correlation_id=correlation_id,
            )
        )
        if body.signal == "cancellationConfirmed":
            # The cancellation record moves to done (+ effective date) and
            # publishes its own state-change event alongside the order's.
            active = repository.load_active_cancellation(conn, order_id)
            if active is not None:
                repository.update_cancellation_state(
                    conn,
                    str(active["id"]),
                    state="done",
                    effective_cancellation_date=datetime.now(UTC),
                )
                rows.append(
                    events.write_cancel_state_change_event(
                        conn,
                        service_order_id=order_id,
                        product_order_id=str(order["product_order_id"]),
                        cancellation_id=str(active["id"]),
                        state="done",
                        correlation_id=correlation_id,
                    )
                )
        # PONR facts (orthogonal to the signal): stored on the item,
        # monotonic true-only, never a state transition by themselves (D9).
        reported_at = datetime.now(UTC).isoformat()
        for fact in facts:
            if not fact.pastPONR:
                continue  # the contract is true-only; defensive no-op
            repository.update_item_ponr(
                conn,
                fact.itemId,
                ponr_details=domain.ponr_report_entry(
                    reported_by=fact.reportedBy,
                    details=fact.details,
                    reported_at=reported_at,
                ),
            )
        updated = _load_order_or_404(conn, order_id)
        return rows, updated

    rows, updated = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return TmfResponse(200, orders.service_order_to_resource(updated))


# --------------------------------------------------------------------------
# POST /serviceOrder/{id}/hold  |  .../unhold
# --------------------------------------------------------------------------


def _state_action(request: TmfRequest, target: str, source: str) -> TmfResponse:
    """Shared hold/unhold core: state-guarded transition + one event."""
    order_id = _order_id_from_path(request)
    orders.authorize_command(resource_id=order_id)
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> tuple[OutboxRow, dict[str, Any]]:
        order = _load_order_or_404(conn, order_id)
        current_state = str(order["state"])
        # The dedicated actions are state-guarded: hold only from
        # inProgress, unhold only from held — anything else is a 409 and the
        # order is unchanged (no event).
        if current_state != source:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    f"Service order in state '{current_state}' cannot be "
                    f"{'held' if target == 'held' else 'released'}; expected "
                    f"'{source}'"
                ),
            )
        domain.validate_transition(current_state, target)
        repository.update_service_order_state(conn, order_id, target)
        row = events.write_state_change_event(
            conn,
            service_order_id=order_id,
            product_order_id=str(order["product_order_id"]),
            state=target,
            correlation_id=correlation_id,
        )
        updated = _load_order_or_404(conn, order_id)
        return row, updated

    row, updated = db.transaction(work, provider=deps.get_provider())
    events.publish_rows([row], provider=deps.get_provider())
    return TmfResponse(200, orders.service_order_to_resource(updated))


def hold_service_order(request: TmfRequest) -> TmfResponse:
    """``POST /serviceOrder/{id}/hold`` — ``inProgress → held``."""
    return _state_action(request, target="held", source="inProgress")


def unhold_service_order(request: TmfRequest) -> TmfResponse:
    """``POST /serviceOrder/{id}/unhold`` — ``held → inProgress``."""
    return _state_action(request, target="inProgress", source="held")


report_handler = tmf_handler(
    report_fulfillment_status,
    idempotency=IdempotencySpec(required=True),
    handler_name="serviceOrder.fulfillmentStatusReport",
    auth=auth_config(),
)

hold_handler = tmf_handler(
    hold_service_order,
    idempotency=IdempotencySpec(required=False),
    handler_name="serviceOrder.hold",
    auth=auth_config(),
)

unhold_handler = tmf_handler(
    unhold_service_order,
    idempotency=IdempotencySpec(required=False),
    handler_name="serviceOrder.unhold",
    auth=auth_config(),
)
