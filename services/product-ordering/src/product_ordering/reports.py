"""The status-report, hold and unhold handlers (design §1, §3.2, D6 — task
4.5). Galaxy-extension operations under the TMF622 base path:

- ``report`` — ``POST /productOrder/{id}/fulfillmentStatusReport``: the
  signal mapping (domain §3.2), the ``pastPONR`` fact attach (requires an
  active cancellation; ``cancellationConfirmed`` + ``pastPONR`` does **not**
  transition), held → 409, unknown order → 404, ``Idempotency-Key`` required
  (redelivery replays the original result — no second state change, no second
  event);
- ``hold`` / ``unhold`` — ``POST /productOrder/{id}/hold`` / ``.../unhold``:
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
from galaxy_common.auth import current_caller
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from pydantic import BaseModel, ConfigDict, ValidationError

from product_ordering import audit, deps, domain, events, orders, repository, rollup
from product_ordering.config import auth_config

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


class PastPonrDetails(BaseModel):
    """Optional detail of the work past PONR (contract › PastPonrReport)."""

    reportedBy: str | None = None
    details: str | None = None


class FulfillmentStatusReport(BaseModel):
    """The closed report payload (contract › FulfillmentStatusReport)."""

    model_config = ConfigDict(extra="forbid")

    signal: Signal
    pastPONR: bool = False
    pastPonrDetails: PastPonrDetails | None = None


def _load_order_or_404(conn: Any, order_id: str) -> dict[str, Any]:
    order = repository.load_order(conn, order_id)
    if order is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return order


def _order_id_from_path(request: TmfRequest) -> str:
    order_id = orders.path_id(request, "productOrder")
    if order_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        return str(uuid.UUID(order_id))
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc


# --------------------------------------------------------------------------
# POST /productOrder/{id}/fulfillmentStatusReport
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
    # add-entity-audit-trail: the audit actor (the verified caller — design
    # D8), resolved before the transaction.
    actor = audit.actor_for(current_caller())

    def work(conn: Any) -> tuple[list[OutboxRow], dict[str, Any]]:
        order = _load_order_or_404(conn, order_id)
        current_state = str(order["state"])

        active = repository.load_active_cancellation(conn, order_id)
        # The pastPONR fact requires an active cancellation (else 409).
        domain.require_active_cancellation_for_past_ponr(
            body.pastPONR, active is not None
        )

        rows: list[OutboxRow] = []
        transitions = domain.past_ponr_transitions(body.signal, body.pastPONR)
        if transitions:
            target = domain.map_signal(body.signal, current_state)
            repository.update_order_state(conn, order_id, target)
            # add-entity-audit-trail (design › Workflows 6): the order's state
            # transition for this signal — one ``stateChange`` entry per
            # accepted transition (old/new state), in this same transaction.
            audit.write(
                conn,
                entity_type="productOrder",
                entity_id=order["external_id"] or order_id,
                action="stateChange",
                actor=actor,
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"state": current_state},
                new_values={"state": target},
                context={"signal": body.signal},
            )
            rows.append(
                events.write_state_change_event(
                    conn, order_id=order_id, state=target, correlation_id=correlation_id
                )
            )
            if body.signal == "cancellationConfirmed" and active is not None:
                # The cancellation record moves to done (+ effective date) and
                # publishes its own state-change event alongside the order's.
                repository.update_cancellation_state(
                    conn,
                    str(active["id"]),
                    state="done",
                    effective_cancellation_date=datetime.now(UTC),
                )
                rows.append(
                    events.write_cancel_state_change_event(
                        conn,
                        order_id=order_id,
                        cancellation_id=str(active["id"]),
                        state="done",
                        correlation_id=correlation_id,
                    )
                )
            # Umbrella roll-up hook (ADR-0044; design › Workflows › roll-up
            # applier): a child state change re-evaluates its parent umbrella
            # in this same transaction; an umbrella leaving `pending` (via
            # `informationProvided`) for `inProgress` is re-evaluated too —
            # the delivered transition event above comes first.
            parent_row = rollup.apply_child_rollup(
                conn, order_id, correlation_id=correlation_id
            )
            if parent_row is not None:
                rows.append(parent_row)
            if target == "inProgress" and current_state in ("pending", "held"):
                own_row = rollup.apply_rollup(
                    conn, order_id, correlation_id=correlation_id
                )
                if own_row is not None:
                    rows.append(own_row)
        if body.pastPONR and active is not None:
            # Attach the PONR fact to the cancellation record (D7 — reported,
            # never a silent cancelled; the follow-on decision is change 6's).
            details = body.pastPonrDetails
            ponr_report: dict[str, Any] = {
                "pastPONR": True,
                "reportedAt": datetime.now(UTC).isoformat(),
            }
            if details is not None:
                if details.reportedBy is not None:
                    ponr_report["reportedBy"] = details.reportedBy
                if details.details is not None:
                    ponr_report["details"] = details.details
            repository.attach_ponr_report(conn, str(active["id"]), ponr_report)
        updated = _load_order_or_404(conn, order_id)
        return rows, updated

    rows, updated = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return TmfResponse(200, orders.order_to_resource(updated))


# --------------------------------------------------------------------------
# POST /productOrder/{id}/hold  |  .../unhold
# --------------------------------------------------------------------------


def _state_action(request: TmfRequest, target: str, source: str) -> TmfResponse:
    """Shared hold/unhold core: state-guarded transition + one event."""
    order_id = _order_id_from_path(request)
    orders.authorize_command(resource_id=order_id)
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    # add-entity-audit-trail: the audit actor (the verified caller — design
    # D8), resolved before the transaction.
    actor = audit.actor_for(current_caller())

    def work(conn: Any) -> tuple[list[OutboxRow], dict[str, Any]]:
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
                    f"Order in state '{current_state}' cannot be "
                    f"{'held' if target == 'held' else 'released'}; expected "
                    f"'{source}'"
                ),
            )
        domain.validate_transition(current_state, target)
        repository.update_order_state(conn, order_id, target)
        # add-entity-audit-trail (design › Workflows 6): the hold/unhold state
        # transition — one ``stateChange`` entry, in this same transaction.
        audit.write(
            conn,
            entity_type="productOrder",
            entity_id=order["external_id"] or order_id,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_id,
            old_values={"state": current_state},
            new_values={"state": target},
        )
        rows = [
            events.write_state_change_event(
                conn, order_id=order_id, state=target, correlation_id=correlation_id
            )
        ]
        # Umbrella roll-up hook: a child state change re-evaluates its parent;
        # an umbrella unhold (`held → inProgress`) is re-evaluated immediately
        # after the delivered transition (one further event only if the
        # mapped state differs — zero children never complete).
        parent_row = rollup.apply_child_rollup(
            conn, order_id, correlation_id=correlation_id
        )
        if parent_row is not None:
            rows.append(parent_row)
        if target == "inProgress":
            own_row = rollup.apply_rollup(conn, order_id, correlation_id=correlation_id)
            if own_row is not None:
                rows.append(own_row)
        updated = _load_order_or_404(conn, order_id)
        return rows, updated

    rows, updated = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return TmfResponse(200, orders.order_to_resource(updated))


def hold_product_order(request: TmfRequest) -> TmfResponse:
    """``POST /productOrder/{id}/hold`` — ``inProgress → held``."""
    return _state_action(request, target="held", source="inProgress")


def unhold_product_order(request: TmfRequest) -> TmfResponse:
    """``POST /productOrder/{id}/unhold`` — ``held → inProgress``."""
    return _state_action(request, target="inProgress", source="held")


report_handler = tmf_handler(
    report_fulfillment_status,
    idempotency=IdempotencySpec(required=True),
    handler_name="productOrder.fulfillmentStatusReport",
    auth=auth_config(),
)

hold_handler = tmf_handler(
    hold_product_order,
    idempotency=IdempotencySpec(required=False),
    handler_name="productOrder.hold",
    auth=auth_config(),
)

unhold_handler = tmf_handler(
    unhold_product_order,
    idempotency=IdempotencySpec(required=False),
    handler_name="productOrder.unhold",
    auth=auth_config(),
)
