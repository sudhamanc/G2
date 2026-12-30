"""The ``cancelProductOrder`` handlers (design §1, §3.3, D7 — task 4.5).

- ``cancel`` — ``POST /cancelProductOrder`` (TMF622 v5 published resource):
  creates the cancellation record and moves the order per the §3.3 mapping —
  ``acknowledged`` (no fulfillment work) → ``cancelled`` immediately (three
  outbox rows in one transaction); ``inProgress``/``held`` →
  ``pendingCancellation``; final state / active cancellation → 409.
- ``cancel_item`` — ``GET /cancelProductOrder/{id}`` (incl. the
  ``pastPonrReport`` PONR fact).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    authorize,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.order_scope import order_read_item_authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_ordering import audit, deps, domain, events, orders, repository, rollup
from product_ordering.config import API_BASE_PATH, auth_config

__all__ = ["cancel_handler", "cancel_item_handler"]

#: The dedicated Cedar read action and resource types (ADR-0050, design ›
#: Handlers row 4): the collection gate is decided before any load and the
#: record decision on the cancellation's parent ``ProductOrder`` carries the
#: order's effective customer keys.
_READ_ACTION = "readProductOrderData"
_COLLECTION_RESOURCE = "ProductOrderCollection"
_RECORD_RESOURCE = "ProductOrder"


# --------------------------------------------------------------------------
# Closed create model (contract › CancelProductOrderCreate)
# --------------------------------------------------------------------------


class ProductOrderRef(BaseModel):
    """A reference to an existing product order (contract › ProductOrderRef)."""

    id: str = Field(min_length=1)


class CancelProductOrderCreate(BaseModel):
    """The closed cancellation payload: any key outside
    ``{productOrder, cancellationReason, requestedCancellationDate}`` —
    including ``state``, ``id``, ``href`` and ``creationDate`` — is rejected
    with a TMF 400 naming the key."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    productOrder: ProductOrderRef
    cancellationReason: str | None = None
    requestedCancellationDate: datetime | None = None


# --------------------------------------------------------------------------
# Resource mapping
# --------------------------------------------------------------------------


def cancellation_to_resource(cancellation: dict[str, Any]) -> dict[str, Any]:
    """Map a cancellation record to the TMF ``CancelProductOrder`` body."""
    body: dict[str, Any] = {
        "id": cancellation["id"],
        "href": f"{API_BASE_PATH}/cancelProductOrder/{cancellation['id']}",
        "@type": "CancelProductOrder",
        "productOrder": {"@type": "ProductOrderRef", "id": cancellation["order_id"]},
        "state": cancellation["state"],
    }
    if cancellation["cancellation_reason"] is not None:
        body["cancellationReason"] = cancellation["cancellation_reason"]
    if cancellation["requested_cancellation_date"] is not None:
        body["requestedCancellationDate"] = cancellation["requested_cancellation_date"]
    if cancellation["effective_cancellation_date"] is not None:
        body["effectiveCancellationDate"] = cancellation["effective_cancellation_date"]
    created = cancellation.get("created_at")
    if created is not None:
        body["creationDate"] = created
    ponr = cancellation.get("ponr_report")
    if isinstance(ponr, dict):
        body["pastPonrReport"] = ponr
    return body


# --------------------------------------------------------------------------
# POST /cancelProductOrder
# --------------------------------------------------------------------------


def create_cancellation(request: TmfRequest) -> TmfResponse:
    """Accept a cancellation request (design §3.3 — one transaction)."""
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    try:
        body = CancelProductOrderCreate.model_validate(request.json)
    except ValidationError as exc:
        raise orders.validation_error(exc) from exc

    # Authorize before any work (the referenced order id comes from the body).
    orders.authorize_command(resource_id=body.productOrder.id)

    try:
        order_uuid = str(uuid.UUID(body.productOrder.id))
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    # add-entity-audit-trail: the audit actor (the verified caller — design
    # D8), resolved before the transaction.
    actor = audit.actor_for(current_caller())

    def work(
        conn: Any,
    ) -> tuple[OutboxRow, OutboxRow, OutboxRow, OutboxRow | None, str, dict[str, Any]]:
        order = repository.load_order(conn, order_uuid)
        if order is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # One active cancellation per order (re-read inside the transaction —
        # confirm-vs-new-cancel races resolve to a clean 409).
        if repository.load_active_cancellation(conn, order_uuid) is not None:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="Order already has an active cancellation",
            )
        plan = domain.plan_cancellation(str(order["state"]))

        created_at = datetime.now(UTC)
        cancellation_id = repository.insert_cancellation(
            conn,
            order_id=order_uuid,
            state="acknowledged",
            cancellation_reason=body.cancellationReason,
            requested_cancellation_date=body.requestedCancellationDate,
        )
        # The record's task state follows the order (§3.3): the immediate case
        # goes acknowledged → done (+ effective date) in this transaction.
        effective = created_at if plan.immediate else None
        repository.update_cancellation_state(
            conn,
            cancellation_id,
            state=plan.record_state,
            effective_cancellation_date=effective,
        )
        repository.update_order_state(conn, order_uuid, plan.order_target)
        # add-entity-audit-trail (design › Workflows 6): the order's state
        # transition for this cancellation step — one ``stateChange`` entry per
        # accepted transition (old/new state), in this same transaction. The
        # final cancellation entry (the immediate ``→ cancelled`` case) carries
        # the cancellation reason in ``context``; the multi-step flow
        # (assessingCancellation → pendingCancellation → cancelled) records one
        # entry per step across its transition transactions.
        audit.write(
            conn,
            entity_type="productOrder",
            entity_id=order["external_id"] or order_uuid,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=order_uuid,
            old_values={"state": order["state"]},
            new_values={"state": plan.order_target},
            context={
                "cancellationReason": body.cancellationReason,
                "cancellationId": cancellation_id,
            },
        )

        # Three outbox rows in one transaction (exactly one per effect).
        cancellation = {
            "id": cancellation_id,
            "order_id": order_uuid,
            "state": plan.record_state,
            "cancellation_reason": body.cancellationReason,
            "requested_cancellation_date": (
                body.requestedCancellationDate.isoformat()
                if body.requestedCancellationDate
                else None
            ),
            "ponr_report": None,
            "effective_cancellation_date": effective.isoformat() if effective else None,
            "created_at": created_at.isoformat(),
            "updated_at": created_at.isoformat(),
        }
        create_row = events.write_cancel_create_event(
            conn,
            order_id=order_uuid,
            cancellation_id=cancellation_id,
            creation_date=created_at.isoformat(),
            correlation_id=correlation_id,
        )
        cancel_state_row = events.write_cancel_state_change_event(
            conn,
            order_id=order_uuid,
            cancellation_id=cancellation_id,
            state=plan.record_state,
            correlation_id=correlation_id,
        )
        order_state_row = events.write_state_change_event(
            conn,
            order_id=order_uuid,
            state=plan.order_target,
            correlation_id=correlation_id,
        )
        # Umbrella roll-up hook (ADR-0044): cancelling (or moving into a
        # cancellation state) a child order re-evaluates its parent umbrella in
        # this same transaction; a standalone umbrella/transactional order has
        # no parent and publishes no parent event.
        rollup_row = rollup.apply_child_rollup(
            conn, order_uuid, correlation_id=correlation_id
        )
        return (
            create_row,
            cancel_state_row,
            order_state_row,
            rollup_row,
            plan.order_target,
            cancellation,
        )

    (
        create_row,
        cancel_state_row,
        order_state_row,
        rollup_row,
        order_target,
        cancellation,
    ) = db.transaction(work, provider=deps.get_provider())
    published_rows = [create_row, cancel_state_row, order_state_row]
    if rollup_row is not None:
        published_rows.append(rollup_row)
    events.publish_rows(
        published_rows,
        provider=deps.get_provider(),
    )
    # The 201 body is the cancellation resource **as accepted** (contract ›
    # 201: "The created cancellation resource (state `acknowledged`)") — the
    # record's task-state progression (design §3.3) and the order's new state
    # are carried by the events and the ``X-ProductOrderState`` header.
    accepted = dict(cancellation)
    accepted["state"] = "acknowledged"
    accepted["effective_cancellation_date"] = None
    resource = cancellation_to_resource(accepted)
    return TmfResponse(
        201,
        resource,
        headers={"Location": resource["href"], "X-ProductOrderState": order_target},
    )


# --------------------------------------------------------------------------
# GET /cancelProductOrder/{id}
# --------------------------------------------------------------------------


def get_cancellation(request: TmfRequest) -> TmfResponse:
    """Read one cancellation resource (design › Handlers row 4; fail closed).

    Order of checks: parse/validate the path id first (malformed → 404 with no
    policy call or SQL); collection gate decision on ``ProductOrderCollection``
    before any load (deny → 403, unavailable → 503 before any order load);
    ``load_cancellation`` plus the parent order's effective customer keys in
    one transaction (unknown cancellation → 404); record decision on the
    parent ``ProductOrder`` with ``resource_id`` = parent order id and
    ``targetCustomers`` = the effective keys (out-of-scope or no-customer →
    403 with no cancellation data); allow → the cancellation resource.
    """
    cancellation_id = str(
        orders.uuid_or_404(orders.path_id(request, "cancelProductOrder"))
    )
    # Gate decision always before loading anything: an unauthorized caller
    # cannot probe existence and an outage fails closed before any load.
    authorize(
        action=_READ_ACTION,
        resource=_COLLECTION_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )

    def work(conn: Any) -> tuple[dict[str, Any] | None, list[str]]:
        cancellation = repository.load_cancellation(conn, cancellation_id)
        if cancellation is None:
            return None, []
        effective_keys = repository.list_order_customers(
            conn, str(cancellation["order_id"])
        )
        return cancellation, effective_keys

    cancellation, effective_keys = db.transaction(work, provider=deps.get_provider())
    if cancellation is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    # Record decision on the parent order; loaded rows are discarded on a
    # deny (no cancellation data in the 403/503 body).
    order_read_item_authorize(
        action=_READ_ACTION,
        resource=_RECORD_RESOURCE,
        resource_id=str(cancellation["order_id"]),
        target_customers=effective_keys,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return TmfResponse(200, cancellation_to_resource(cancellation))


def cancel_item_business(request: TmfRequest) -> TmfResponse:
    method = request.method.upper()
    if method == "GET":
        return get_cancellation(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


cancel_handler = tmf_handler(
    create_cancellation,
    idempotency=IdempotencySpec(required=True),
    handler_name="cancelProductOrder.create",
    auth=auth_config(),
)

cancel_item_handler = tmf_handler(
    cancel_item_business,
    handler_name="cancelProductOrder.item",
    auth=auth_config(),
)
