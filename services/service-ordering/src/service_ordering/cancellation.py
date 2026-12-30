"""The ``cancelServiceOrder`` handlers and the cancellation-propagation core
(design §1, §3.3, §3.5, D11 — task 4.5).

- ``cancel`` — ``POST /cancelServiceOrder`` (TMF641 v4.2 published resource):
  creates the cancellation record and moves the service order per the §3.3
  mapping — ``acknowledged``/``pending`` (no fulfillment work) → ``cancelled``
  immediately (three outbox rows in one transaction); ``inProgress``/``held``
  → ``pendingCancellation``; final state / active cancellation → 409; **any
  item past PONR → blocked**: the record is written with the ``ponr_report``
  attached, the state is unchanged and **no** events are published (the
  situation is reported for follow-on handling, never silently dropped).
- ``cancel_item`` — ``GET /cancelServiceOrder/{id}`` (incl. the
  ``pastPonrReport``).
- :func:`propagate_cancellation` — the ``CancelProductOrderCreateEvent`` path
  (§3.5): the same per-order logic over every service order of the product
  order, naturally idempotent (a redelivered event finds terminal states and
  transitions nothing).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation
from galaxy_common.order_scope import order_read_item_authorize
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from service_ordering import deps, domain, events, orders, repository
from service_ordering.config import API_BASE_PATH, auth_config

_logger = logging.getLogger(__name__)

#: The order-read authorization action and resource types (design › Handlers
#: row 7, D2): the collection gate before any load and the record decision
#: on the parent service order carrying the product order's current keys.
_READ_ACTION = "readServiceOrderData"
_COLLECTION_RESOURCE = "ServiceOrderCollection"
_SERVICE_ORDER_RESOURCE = "ServiceOrder"

__all__ = [
    "CancellationResult",
    "apply_cancellation",
    "cancel_handler",
    "cancel_item_handler",
    "cancellation_to_resource",
    "propagate_cancellation",
]


# --------------------------------------------------------------------------
# Closed create model (contract › CancelServiceOrderCreate)
# --------------------------------------------------------------------------


class ServiceOrderRef(BaseModel):
    """A reference to an existing service order (contract › ServiceOrderRef)."""

    id: str = Field(min_length=1)


class CancelServiceOrderCreate(BaseModel):
    """The closed cancellation payload: any key outside
    ``{serviceOrder, cancellationReason, requestedCancellationDate,
    completionMessage}`` — including ``state``, ``id``, ``href`` and
    ``creationDate`` — is rejected with a TMF 400 naming the key."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    serviceOrder: ServiceOrderRef
    cancellationReason: str | None = None
    requestedCancellationDate: datetime | None = None
    completionMessage: str | None = None


# --------------------------------------------------------------------------
# Resource mapping
# --------------------------------------------------------------------------


def cancellation_to_resource(cancellation: dict[str, Any]) -> dict[str, Any]:
    """Map a cancellation record to the TMF ``CancelServiceOrder`` body."""
    body: dict[str, Any] = {
        "id": cancellation["id"],
        "href": f"{API_BASE_PATH}/cancelServiceOrder/{cancellation['id']}",
        "@type": "CancelServiceOrder",
        "serviceOrder": {
            "@type": "ServiceOrderRef",
            "id": cancellation["service_order_id"],
        },
        "state": cancellation["state"],
    }
    if cancellation["cancellation_reason"] is not None:
        body["cancellationReason"] = cancellation["cancellation_reason"]
    if cancellation["requested_cancellation_date"] is not None:
        body["requestedCancellationDate"] = cancellation["requested_cancellation_date"]
    if cancellation["effective_cancellation_date"] is not None:
        body["effectiveCancellationDate"] = cancellation["effective_cancellation_date"]
    if cancellation["completion_message"] is not None:
        body["completionMessage"] = cancellation["completion_message"]
    created = cancellation.get("created_at")
    if created is not None:
        body["creationDate"] = created
    ponr = cancellation.get("ponr_report")
    if isinstance(ponr, dict):
        body["pastPonrReport"] = ponr
    return body


# --------------------------------------------------------------------------
# The shared per-order cancellation core (§3.3 / §3.5)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CancellationResult:
    """What :func:`apply_cancellation` did to one service order.

    ``kind`` is ``immediate`` / ``pending`` (accepted — the record and the
    service order moved, ``rows`` carries the outbox rows), ``blocked`` (an
    item is past PONR — the record carries the ``ponr_report``, no state
    change, no events) or ``skipped`` (final state or an active cancellation
    — nothing done; the direct command 409s, the event path skips).
    """

    kind: str
    rows: list[OutboxRow] = field(default_factory=list)
    cancellation: dict[str, Any] | None = None
    target_state: str | None = None
    reason: str | None = None


def apply_cancellation(
    conn: Any,
    order_id: str,
    *,
    cancellation_reason: str | None,
    requested_cancellation_date: datetime | None,
    completion_message: str | None,
    correlation_id: str,
) -> CancellationResult:
    """Apply the §3.3 cancellation mapping to one service order **inside the
    caller's transaction** (the direct command and the event propagation
    share it).

    OCC (design §2 OCC table, T-16): the service order is **re-loaded by id
    inside this transaction** and its state taken from the fresh row — a state
    read in an earlier transaction must never drive the transition. The state
    UPDATE is conditional on that fresh state; a zero-row update (the state
    changed between the reload and the UPDATE) raises a state conflict so the
    caller's transaction rolls back — a lost race becomes a clean 409 (direct
    command) or a no-op (event path), never a silent overwrite with a
    disallowed transition.

    Check order: unknown order, an active cancellation or a final state →
    ``skipped``; then any item past PONR → ``blocked`` (record +
    ``ponr_report``, no state change, no events); else the state mapping
    (``immediate`` / ``pending``).
    """
    order = repository.load_service_order(conn, order_id)
    if order is None:
        return CancellationResult(kind="skipped", reason="Service order not found")
    state = str(order["state"])
    product_order_id = str(order["product_order_id"])

    # One active cancellation per service order (re-read inside the
    # transaction — confirm-vs-new-cancel races resolve to a clean 409).
    if repository.load_active_cancellation(conn, order_id) is not None:
        return CancellationResult(
            kind="skipped", reason="Service order already has an active cancellation"
        )
    if state in domain.FINAL_STATES:
        return CancellationResult(
            kind="skipped",
            reason=f"Service order in state '{state}' cannot be cancelled",
        )

    items = repository.load_items(conn, order_id)
    any_past_ponr = any(bool(item["past_ponr"]) for item in items)
    if any_past_ponr:
        # Blocked: the record is written with the ponr_report attached; the
        # service order is NOT cancelled and NO events are published (the
        # spec requires events for *accepted* cancellations; a blocked one is
        # reported, not accepted).
        cancellation_id = repository.insert_cancellation(
            conn,
            service_order_id=order_id,
            state="accepted",
            cancellation_reason=cancellation_reason,
            requested_cancellation_date=requested_cancellation_date,
            completion_message=completion_message,
        )
        ponr_items = [
            {
                "serviceOrderItemId": str(item["id"]),
                **(
                    {"details": item["ponr_details"].get("details")}
                    if isinstance(item.get("ponr_details"), dict)
                    and item["ponr_details"].get("details")
                    else {}
                ),
            }
            for item in items
            if bool(item["past_ponr"])
        ]
        repository.attach_ponr_report(
            conn,
            cancellation_id,
            {
                "pastPONR": True,
                "items": ponr_items,
                "reportedAt": datetime.now(UTC).isoformat(),
            },
        )
        cancellation = repository.load_cancellation(conn, cancellation_id)
        return CancellationResult(
            kind="blocked", cancellation=cancellation, target_state=state
        )

    plan = domain.plan_cancellation(state)
    created_at = datetime.now(UTC)
    cancellation_id = repository.insert_cancellation(
        conn,
        service_order_id=order_id,
        state="accepted",
        cancellation_reason=cancellation_reason,
        requested_cancellation_date=requested_cancellation_date,
        completion_message=completion_message,
    )
    # The record's task state follows the service order (§3.3): the immediate
    # case goes accepted → done (+ effective date) in this transaction.
    effective = created_at if plan.immediate else None
    repository.update_cancellation_state(
        conn,
        cancellation_id,
        state=plan.record_state,
        effective_cancellation_date=effective,
    )
    # OCC-safe state update: conditional on the state re-loaded in this
    # transaction; zero rows = a lost race → roll back, never overwrite.
    if not repository.update_service_order_state(
        conn, order_id, plan.order_target, expected_state=state
    ):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="Service order state changed concurrently",
        )

    # Three outbox rows in one transaction (exactly one per effect).
    rows = [
        events.write_cancel_create_event(
            conn,
            service_order_id=order_id,
            product_order_id=product_order_id,
            cancellation_id=cancellation_id,
            creation_date=created_at.isoformat(),
            correlation_id=correlation_id,
        ),
        events.write_cancel_state_change_event(
            conn,
            service_order_id=order_id,
            product_order_id=product_order_id,
            cancellation_id=cancellation_id,
            state=plan.record_state,
            correlation_id=correlation_id,
        ),
        events.write_state_change_event(
            conn,
            service_order_id=order_id,
            product_order_id=product_order_id,
            state=plan.order_target,
            correlation_id=correlation_id,
        ),
    ]
    cancellation = repository.load_cancellation(conn, cancellation_id)
    return CancellationResult(
        kind="immediate" if plan.immediate else "pending",
        rows=rows,
        cancellation=cancellation,
        target_state=plan.order_target,
    )


# --------------------------------------------------------------------------
# POST /cancelServiceOrder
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
        body = CancelServiceOrderCreate.model_validate(request.json)
    except ValidationError as exc:
        raise orders.validation_error(exc) from exc

    # Authorize before any work (the referenced service order id comes from
    # the body).
    orders.authorize_command(resource_id=body.serviceOrder.id)

    try:
        order_uuid = str(uuid.UUID(body.serviceOrder.id))
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    def work(conn: Any) -> CancellationResult:
        order = repository.load_service_order(conn, order_uuid)
        if order is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        # apply_cancellation re-loads the order inside this same transaction
        # (OCC — design §2): the load above exists for the 404.
        result = apply_cancellation(
            conn,
            order_uuid,
            cancellation_reason=body.cancellationReason,
            requested_cancellation_date=body.requestedCancellationDate,
            completion_message=body.completionMessage,
            correlation_id=correlation_id,
        )
        if result.kind == "skipped":
            # Final state / active cancellation → 409 (state unchanged).
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=result.reason or "Cancellation is not allowed",
            )
        return result

    result = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(result.rows, provider=deps.get_provider())

    # The 201 body is the cancellation resource **as accepted** (contract ›
    # 201 example: state ``accepted``) — the record's task-state progression
    # and the service order's new state are carried by the events and the
    # ``X-ServiceOrderState`` header. A PONR-blocked cancellation carries the
    # ``pastPonrReport`` and reports no new service-order state (the state is
    # unchanged), so the header is omitted.
    assert result.cancellation is not None
    accepted = dict(result.cancellation)
    accepted["state"] = "accepted"
    accepted["effective_cancellation_date"] = None
    resource = cancellation_to_resource(accepted)
    headers: dict[str, str] = {"Location": resource["href"]}
    if result.kind != "blocked" and result.target_state is not None:
        headers["X-ServiceOrderState"] = result.target_state
    return TmfResponse(201, resource, headers=headers)


# --------------------------------------------------------------------------
# GET /cancelServiceOrder/{id}
# --------------------------------------------------------------------------


def _authorize_read_gate() -> None:
    """The collection gate every order-read handler makes before any load."""
    authorize(
        action=_READ_ACTION,
        resource=_COLLECTION_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def get_cancellation(request: TmfRequest) -> TmfResponse:
    """Read one cancellation resource (incl. the ``pastPonrReport``).

    Policy-decided read flow (design › Handlers row 7): parse/validate first
    (a malformed cancellation id is 404 with no policy call), collection gate
    before any load, then the cancellation with its service order's
    product-order customer keys in one transaction (unknown cancellation or a
    missing parent service order → 404), the record decision on ``ServiceOrder``
    with the parent service order id and the product order's current keys
    (deny/no customer → 403 with no cancellation data), then the resource.
    """
    segments = [segment for segment in request.path.split("/") if segment]
    cancellation_id: str | None = None
    if "cancelServiceOrder" in segments:
        index = segments.index("cancelServiceOrder")
        if index + 1 < len(segments):
            cancellation_id = segments[index + 1]
    if cancellation_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        uuid.UUID(cancellation_id)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc
    cancel_id = cancellation_id

    _authorize_read_gate()

    def load(conn: Any) -> tuple[dict[str, Any] | None, str, list[str]]:
        cancellation = repository.load_cancellation(conn, cancel_id)
        if cancellation is None:
            return None, "", []
        service_order_id = str(cancellation["service_order_id"])
        product_order_id = repository.service_order_product_order_id(
            conn, service_order_id
        )
        if product_order_id is None:
            # Defensive 404: a cancellation whose parent service order is gone.
            return None, "", []
        customer_keys = repository.list_product_order_customers(conn, product_order_id)
        return cancellation, service_order_id, customer_keys

    cancellation, service_order_id, customer_keys = db.transaction(
        load, provider=deps.get_provider()
    )
    if cancellation is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    order_read_item_authorize(
        action=_READ_ACTION,
        resource=_SERVICE_ORDER_RESOURCE,
        resource_id=service_order_id,
        target_customers=customer_keys,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return TmfResponse(200, cancellation_to_resource(cancellation))


def cancel_item_business(request: TmfRequest) -> TmfResponse:
    method = request.method.upper()
    if method == "GET":
        return get_cancellation(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


# --------------------------------------------------------------------------
# The event path: cancellation propagation (§3.5)
# --------------------------------------------------------------------------


def propagate_cancellation(
    product_order_id: str, *, correlation_id: str
) -> list[OutboxRow]:
    """Propagate a product-order cancellation to every service order of the
    order (design §3.5 — the ``CancelProductOrderCreateEvent`` path).

    One transaction per service order; each apply transaction **re-loads the
    order row inside itself** and derives the transition from the fresh state
    (design §2 OCC table, T-16), so a concurrent state change committing
    between the load below and an apply transaction is never overwritten —
    the apply re-plans from the fresh state or no-ops (logged). Each accepted
    cancellation publishes its events; a redelivered event finds terminal
    states and transitions nothing (naturally idempotent). Items past PONR
    are reported, never silently cancelled. Returns the published rows (for
    the caller's post-commit publish).
    """
    orders_by_product_order = db.transaction(
        lambda conn: repository.load_service_orders_by_product_order(
            conn, product_order_id
        ),
        provider=deps.get_provider(),
    )
    # Only the ids travel to the apply transactions — the order rows are
    # re-loaded inside each apply transaction (never trust the load below).
    order_ids = [str(order["id"]) for order in orders_by_product_order]
    published: list[OutboxRow] = []
    for order_id in order_ids:

        def work(conn: Any, order_id: str = order_id) -> CancellationResult:
            return apply_cancellation(
                conn,
                order_id,
                cancellation_reason=None,
                requested_cancellation_date=None,
                completion_message=None,
                correlation_id=correlation_id,
            )

        try:
            result = db.transaction(work, provider=deps.get_provider())
        except TmfApiError as exc:
            if exc.kind is TmfErrorKind.STATE_CONFLICT:
                # A concurrent state change won the race: the apply
                # transaction rolled back — a clean no-op, never an
                # overwrite with a disallowed transition (design §2).
                _logger.warning(
                    "Cancellation propagation skipped service order %s: the "
                    "state changed concurrently",
                    order_id,
                )
                continue
            raise
        if result.kind in ("immediate", "pending"):
            events.publish_rows(result.rows, provider=deps.get_provider())
            published.extend(result.rows)
        # ``blocked`` and ``skipped`` publish nothing (a blocked cancellation
        # is reported on its record; a skipped one is already terminal or in
        # flight).
    return published


cancel_handler = tmf_handler(
    create_cancellation,
    idempotency=IdempotencySpec(required=True),
    handler_name="cancelServiceOrder.create",
    auth=auth_config(),
)

cancel_item_handler = tmf_handler(
    cancel_item_business,
    handler_name="cancelServiceOrder.item",
    auth=auth_config(),
)
