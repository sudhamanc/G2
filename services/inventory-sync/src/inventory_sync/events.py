"""Event publication: EventSpec construction and the outbox → publish ordering
(design §8, task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per **successful**
state change (zero for rejected transitions — the 400/409 paths write
nothing; retries within ``sent`` emit nothing — the state does not change).
The outbox row is written **inside the same DSQL transaction** as the state
change (:class:`~galaxy_common.events.OutboxWriter`, ``assert_no_secrets``
before the row), then published right after commit through the hub publish
boundary (ADR-0001) with the dedicated M2M token (:mod:`inventory_sync.m2m`).

Publication is **at-least-once**: on ``HubPublishError`` the handler logs and
records a ``PublishFailures`` metric and moves on — the response is unaffected
and the hub sweeper republishes the row (retry ownership is layered,
AGENTS.md §2.4). Consumers dedupe on ``eventId`` (== envelope ``id`` ==
outbox row id).

Envelope invariants (contracts/asyncapi/inventory-sync.yaml): all four types
are **order-scoped** — ``orderid`` and ``correlationid`` extensions required,
``source`` = ``urn:galaxy:inventory-sync``; ``subject`` = the instruction id
(``InventoryUpdateStateChangeEvent``) or the projection entry id (the three
state-change events); ``data.eventId`` == envelope ``id``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from galaxy_common import db
from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
)
from galaxy_common.observability import setup_observability

from inventory_sync import deps, repository

__all__ = [
    "ADOPTION_STATE_CHANGE",
    "COMPONENT",
    "INVENTORY_UPDATE_STATE_CHANGE",
    "OUTBOX_TABLE",
    "PRODUCT_STATE_CHANGE",
    "RESOURCE_STATE_CHANGE",
    "SERVICE_STATE_CHANGE",
    "adoption_confirmation_spec",
    "adoption_state_change_spec",
    "confirmation_specs",
    "publish_rows",
    "state_change_spec",
    "write_adoption_confirmation_event",
    "write_adoption_state_event",
    "write_confirmation_events",
    "write_state_change_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "inventory-sync"

#: The component-prefixed outbox table (m-0027/D9 resolution; added to the
#: hub sweeper's ``GALAXY_OUTBOX_TABLES`` registry).
OUTBOX_TABLE = "inventory_sync_outbox"

#: The four event types (contracts/asyncapi/inventory-sync.yaml).
INVENTORY_UPDATE_STATE_CHANGE = "InventoryUpdateStateChangeEvent"
PRODUCT_STATE_CHANGE = "ProductStateChangeEvent"
SERVICE_STATE_CHANGE = "ServiceStateChangeEvent"
RESOURCE_STATE_CHANGE = "ResourceStateChangeEvent"

#: The adoption-batch event (add-installed-base-read-and-adopt; the
#: batch-scoped family — no ``orderid`` extension, subject = the batch id).
ADOPTION_STATE_CHANGE = "InventoryAdoptionStateChangeEvent"

#: The type → event-type mapping (the confirmation transaction's second row).
_TYPE_STATE_CHANGE_EVENTS: dict[str, str] = {
    "product": PRODUCT_STATE_CHANGE,
    "service": SERVICE_STATE_CHANGE,
    "resource": RESOURCE_STATE_CHANGE,
}


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def state_change_spec(
    *,
    update: dict[str, Any],
    state: str,
    last_error: str | None = None,
    confirmed_at: str | None = None,
) -> EventSpec:
    """``InventoryUpdateStateChangeEvent`` — every committed instruction
    transition (accepted, sent, confirmed, failed, cancelled). ``subject`` =
    the instruction id; the body is the instruction subset the contract
    names (``lastError`` on ``failed``, ``confirmedAt`` on ``confirmed``)."""
    body: dict[str, Any] = {
        "id": update["id"],
        "state": state,
        "inventoryType": update["inventory_type"],
        "action": update["action"],
        "orderId": update["order_id"],
        "orderItemId": update["order_item_id"],
        "attempts": update["attempts"],
        "assignedSystemId": update["assigned_system_id"],
    }
    if update.get("site_id"):
        body["siteId"] = update["site_id"]
    if update.get("external_ref"):
        body["externalRef"] = update["external_ref"]
    if last_error:
        body["lastError"] = last_error
    if confirmed_at:
        body["confirmedAt"] = confirmed_at
    return EventSpec(
        component=COMPONENT,
        event_type=INVENTORY_UPDATE_STATE_CHANGE,
        subject=str(update["id"]),
        event={"inventoryUpdate": body},
        order_id=str(update["order_id"]),
    )


def confirmation_specs(
    *,
    update: dict[str, Any],
    projection_entry_id: str,
    confirmed_state: str,
    confirmed_at: str,
) -> tuple[EventSpec, EventSpec]:
    """The confirmation transaction's **two** event specs: the instruction
    state change (``confirmed``) and the type's state-change event. The
    state-change body's ``id`` is the SoT's inventory item id (the external
    reference); the envelope ``subject`` is the projection entry id."""
    instruction_spec = state_change_spec(
        update=update, state="confirmed", confirmed_at=confirmed_at
    )
    inventory_type = str(update["inventory_type"])
    event_type = _TYPE_STATE_CHANGE_EVENTS[inventory_type]
    external_ref = update.get("external_ref") or projection_entry_id
    order_item_id = str(update["order_item_id"])
    site_id = update.get("site_id")

    if inventory_type == "product":
        body: dict[str, Any] = {
            "id": external_ref,
            "status": confirmed_state,
            "productOrderItem": [{"id": order_item_id}],
            "confirmedAt": confirmed_at,
        }
        if site_id:
            body["place"] = [{"id": site_id, "role": "install"}]
    elif inventory_type == "service":
        body = {
            "id": external_ref,
            "state": confirmed_state,
            "serviceOrderItem": [{"id": order_item_id}],
            "confirmedAt": confirmed_at,
        }
        if site_id:
            body["place"] = [{"id": site_id, "role": "install"}]
    else:
        body = {
            "id": external_ref,
            "state": confirmed_state,
            "resourceCharacteristic": [
                {
                    "name": "galaxyOrderItemRef",
                    "valueType": "string",
                    "value": order_item_id,
                }
            ],
            "confirmedAt": confirmed_at,
        }
        if site_id:
            body["place"] = {"id": site_id, "role": "install"}
    resource_name = {
        "product": "product",
        "service": "service",
        "resource": "resource",
    }[inventory_type]
    state_spec = EventSpec(
        component=COMPONENT,
        event_type=event_type,
        subject=projection_entry_id,
        event={resource_name: body},
        order_id=str(update["order_id"]),
    )
    return instruction_spec, state_spec


# --------------------------------------------------------------------------
# In-transaction outbox writes
# --------------------------------------------------------------------------


def write_state_change_event(
    conn: Executor,
    *,
    update: dict[str, Any],
    state: str,
    correlation_id: str,
    last_error: str | None = None,
    confirmed_at: str | None = None,
) -> OutboxRow:
    """Write the ``InventoryUpdateStateChangeEvent`` row **inside the
    caller's transaction** — every successful state change."""
    spec = state_change_spec(
        update=update, state=state, last_error=last_error, confirmed_at=confirmed_at
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_confirmation_events(
    conn: Executor,
    *,
    update: dict[str, Any],
    projection_entry_id: str,
    confirmed_state: str,
    confirmed_at: str,
    correlation_id: str,
) -> list[OutboxRow]:
    """Write the confirmation transaction's **two** outbox rows (the
    instruction state change + the type state change) in one transaction —
    exactly one event per effect."""
    instruction_spec, state_spec = confirmation_specs(
        update=update,
        projection_entry_id=projection_entry_id,
        confirmed_state=confirmed_state,
        confirmed_at=confirmed_at,
    )
    writer = OutboxWriter(table=OUTBOX_TABLE)
    return [
        writer.write(conn, instruction_spec, correlation_id=correlation_id),
        writer.write(conn, state_spec, correlation_id=correlation_id),
    ]


# --------------------------------------------------------------------------
# Post-commit publication (failure absorbed)
# --------------------------------------------------------------------------


def publish_rows(
    rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None
) -> None:
    """Publish the committed rows after the transaction; never raise.

    On success each row is marked published with a conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row
    stays unpublished and the hub sweeper recovers it; the API response is
    unaffected (the state change already committed).
    """
    publisher = deps.get_publisher()
    for row in rows:
        try:
            publisher.publish(row.envelope)
        except HubPublishError as exc:
            _logger.warning(
                "hub publish failed; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "status": exc.status},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            continue
        except Exception as exc:  # noqa: BLE001 — a publish failure is never fatal
            _logger.warning(
                "hub publish errored; the outbox sweeper will recover the row",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )
            _metrics.add_metric("PublishFailures", "Count", 1)
            continue

        def work(conn: Executor, row_id: str = row.id) -> None:
            repository.mark_outbox_published(conn, row_id)

        try:
            db.transaction(work, provider=provider)
        except Exception as exc:  # noqa: BLE001 — marking is best-effort
            _logger.warning(
                "outbox publish marking failed; the sweeper will republish "
                "(consumers dedupe on eventId)",
                extra={"eventId": row.id, "error_type": type(exc).__name__},
            )


# --------------------------------------------------------------------------
# Adoption events (add-installed-base-read-and-adopt — design D11)
# --------------------------------------------------------------------------
#
# The adoption family is **batch-scoped**: there is no order, so ``orderid``
# is absent (``EventSpec.order_id = None`` omits the extension — the hub
# boundary requires it only for event names containing ``Order``, board ruling
# m-0025) and the subject is the batch id (batch events) or the projection
# entry id (the per-type confirmation events, per the asyncapi contract).


def adoption_state_change_spec(*, batch: dict[str, Any], state: str) -> EventSpec:
    """``InventoryAdoptionStateChangeEvent`` — every committed batch state
    transition (accepted, inProgress, completed, partial, failed, cancelled).
    The body is the batch rollup subset (asyncapi ›
    InventoryAdoptionStateChangeEventBody)."""
    body: dict[str, Any] = {
        "id": batch["id"],
        "state": state,
        "entryCount": batch["entry_count"],
        "adoptedCount": batch["adopted_count"],
        "rejectedCount": batch["rejected_count"],
        "failedCount": batch["failed_count"],
    }
    if batch.get("dispatched_at"):
        body["dispatchedAt"] = batch["dispatched_at"]
    if batch.get("cancelled_at"):
        body["cancelledAt"] = batch["cancelled_at"]
    return EventSpec(
        component=COMPONENT,
        event_type=ADOPTION_STATE_CHANGE,
        subject=str(batch["id"]),
        event={"adoptionBatch": body},
        order_id=None,
    )


def write_adoption_state_event(
    conn: Executor,
    *,
    batch: dict[str, Any],
    state: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``InventoryAdoptionStateChangeEvent`` row **inside the
    caller's transaction** — every committed batch transition."""
    spec = adoption_state_change_spec(batch=batch, state=state)
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def adoption_confirmation_spec(
    *,
    entry: dict[str, Any],
    projection_entry_id: str,
    confirmed_at: str,
) -> EventSpec:
    """The confirmed adopted entry's per-type state-change event — the
    **adoption variant** (asyncapi › Adopted{Product,Service,Resource}State
    ChangeEvent): the same wire type name, batch-scoped envelope, the body
    carries the batch reference (``adoptionBatch.id``) and the confirmation
    timestamp; product uses ``status``, service/resource ``state``. The
    envelope ``subject`` is the projection entry id (the asyncapi contract)."""
    inventory_type = str(entry["inventory_type"])
    event_type = _TYPE_STATE_CHANGE_EVENTS[inventory_type]
    external_ref = entry.get("external_ref") or str(entry["id"])
    site_id = entry.get("site_id")
    batch_ref = {"id": str(entry["batch_id"])}

    if inventory_type == "product":
        body: dict[str, Any] = {
            "id": external_ref,
            "status": "active",
            "adoptionBatch": batch_ref,
            "confirmedAt": confirmed_at,
        }
        if site_id:
            body["place"] = [{"id": site_id, "role": "install"}]
        resource_name = "product"
    elif inventory_type == "service":
        body = {
            "id": external_ref,
            "state": "active",
            "adoptionBatch": batch_ref,
            "confirmedAt": confirmed_at,
        }
        if site_id:
            body["place"] = [{"id": site_id, "role": "install"}]
        resource_name = "service"
    else:
        body = {
            "id": external_ref,
            "state": "active",
            "adoptionBatch": batch_ref,
            "confirmedAt": confirmed_at,
        }
        if site_id:
            body["place"] = {"id": site_id, "role": "install"}
        resource_name = "resource"
    return EventSpec(
        component=COMPONENT,
        event_type=event_type,
        subject=projection_entry_id,
        event={resource_name: body},
        order_id=None,
    )


def write_adoption_confirmation_event(
    conn: Executor,
    *,
    entry: dict[str, Any],
    projection_entry_id: str,
    confirmed_at: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the confirmed adopted entry's per-type state-change row
    **inside the caller's confirmation transaction** (exactly one per
    committed adoption confirmation)."""
    spec = adoption_confirmation_spec(
        entry=entry,
        projection_entry_id=projection_entry_id,
        confirmed_at=confirmed_at,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )
