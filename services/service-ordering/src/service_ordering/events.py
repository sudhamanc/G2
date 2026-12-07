"""Event publication: EventSpec construction and the outbox → publish ordering
(design §7 — task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per **successful**
state change (zero for rejected transitions — the 409 path writes nothing).
The outbox row is written **inside the same DSQL transaction** as the state
change (:class:`~galaxy_common.events.OutboxWriter`, ``assert_no_secrets``
before the row), then published right after commit through the hub publish
boundary (ADR-0001) with the dedicated M2M token (:mod:`service_ordering.m2m`).

Publication is **at-least-once**: on ``HubPublishError`` the handler logs and
records a ``PublishFailures`` metric and moves on — the response is unaffected
and the hub sweeper republishes the row (retry ownership is layered,
AGENTS.md §2.4). Consumers dedupe on ``eventId`` (== envelope ``id`` ==
outbox row id).

Envelope invariants (contracts/asyncapi/service-ordering.yaml; hub ruling
m-0025): the four TMF641 events are **service-order-scoped** — ``subject`` =
the service order id; ``DecompositionFailedEvent`` is **order-scoped** —
``subject`` = the product order id (m-0326: no service order exists on
failure); all five carry the ``orderid`` (= the **product order** id — the
root order) and ``correlationid`` extensions; ``source`` =
``urn:galaxy:service-ordering``; ``data.eventId`` == envelope ``id``.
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

from service_ordering import deps, repository

__all__ = [
    "COMPONENT",
    "OUTBOX_TABLE",
    "cancel_create_spec",
    "cancel_state_change_spec",
    "create_event_spec",
    "decomposition_failed_spec",
    "publish_rows",
    "state_change_spec",
    "write_cancel_create_event",
    "write_cancel_state_change_event",
    "write_create_event",
    "write_decomposition_failed_event",
    "write_state_change_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "service-ordering"

#: The component-prefixed outbox table (m-0027/D12 resolution; added to the
#: hub sweeper's ``GALAXY_OUTBOX_TABLES`` registry).
OUTBOX_TABLE = "service_ordering_outbox"

#: The five event types (contracts/asyncapi/service-ordering.yaml).
SERVICE_ORDER_CREATE = "ServiceOrderCreateEvent"
SERVICE_ORDER_STATE_CHANGE = "ServiceOrderStateChangeEvent"
CANCEL_SERVICE_ORDER_CREATE = "CancelServiceOrderCreateEvent"
CANCEL_SERVICE_ORDER_STATE_CHANGE = "CancelServiceOrderStateChangeEvent"
DECOMPOSITION_FAILED = "DecompositionFailedEvent"


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def create_event_spec(
    *, service_order_id: str, product_order_id: str, resource: dict[str, Any]
) -> EventSpec:
    """``ServiceOrderCreateEvent`` — the **full** created service-order
    resource (so change 9's projections consume it without a read-back hop).
    ``subject`` = the service order id; ``orderid`` = the product order id."""
    return EventSpec(
        component=COMPONENT,
        event_type=SERVICE_ORDER_CREATE,
        subject=service_order_id,
        event={"serviceOrder": resource},
        order_id=product_order_id,
    )


def state_change_spec(
    *, service_order_id: str, product_order_id: str, state: str
) -> EventSpec:
    """``ServiceOrderStateChangeEvent`` — ``{id, state}`` (every successful
    state change: progression, hold/unhold, cancellation states, terminal
    states)."""
    return EventSpec(
        component=COMPONENT,
        event_type=SERVICE_ORDER_STATE_CHANGE,
        subject=service_order_id,
        event={"serviceOrder": {"id": service_order_id, "state": state}},
        order_id=product_order_id,
    )


def cancel_create_spec(
    *,
    service_order_id: str,
    product_order_id: str,
    cancellation_id: str,
    creation_date: str,
) -> EventSpec:
    """``CancelServiceOrderCreateEvent`` — the accepted cancellation."""
    return EventSpec(
        component=COMPONENT,
        event_type=CANCEL_SERVICE_ORDER_CREATE,
        subject=service_order_id,
        event={
            "cancelServiceOrder": {
                "id": cancellation_id,
                "state": "accepted",
                "serviceOrder": {"id": service_order_id},
                "creationDate": creation_date,
            }
        },
        order_id=product_order_id,
    )


def cancel_state_change_spec(
    *,
    service_order_id: str,
    product_order_id: str,
    cancellation_id: str,
    state: str,
) -> EventSpec:
    """``CancelServiceOrderStateChangeEvent`` — each cancellation state
    change (incl. ``done``)."""
    return EventSpec(
        component=COMPONENT,
        event_type=CANCEL_SERVICE_ORDER_STATE_CHANGE,
        subject=service_order_id,
        event={
            "cancelServiceOrder": {
                "id": cancellation_id,
                "state": state,
                "serviceOrder": {"id": service_order_id},
            }
        },
        order_id=product_order_id,
    )


def decomposition_failed_spec(
    *, product_order_id: str, failure_report: dict[str, Any]
) -> EventSpec:
    """``DecompositionFailedEvent`` — the whole-order failure (a component
    event; m-0326). ``subject`` = the **product order** id (no service order
    exists on failure)."""
    return EventSpec(
        component=COMPONENT,
        event_type=DECOMPOSITION_FAILED,
        subject=product_order_id,
        event={"decompositionFailed": failure_report},
        order_id=product_order_id,
    )


# --------------------------------------------------------------------------
# In-transaction outbox writes
# --------------------------------------------------------------------------


def write_create_event(
    conn: Executor,
    *,
    service_order_id: str,
    product_order_id: str,
    resource: dict[str, Any],
    correlation_id: str,
) -> OutboxRow:
    """Write the ``ServiceOrderCreateEvent`` row **inside the caller's
    transaction** (same conn) — decomposition success (design §3.4 step 7)."""
    spec = create_event_spec(
        service_order_id=service_order_id,
        product_order_id=product_order_id,
        resource=resource,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_state_change_event(
    conn: Executor,
    *,
    service_order_id: str,
    product_order_id: str,
    state: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``ServiceOrderStateChangeEvent`` row **inside the caller's
    transaction** — every successful state change."""
    spec = state_change_spec(
        service_order_id=service_order_id,
        product_order_id=product_order_id,
        state=state,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_cancel_create_event(
    conn: Executor,
    *,
    service_order_id: str,
    product_order_id: str,
    cancellation_id: str,
    creation_date: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``CancelServiceOrderCreateEvent`` row in the cancellation
    acceptance transaction."""
    spec = cancel_create_spec(
        service_order_id=service_order_id,
        product_order_id=product_order_id,
        cancellation_id=cancellation_id,
        creation_date=creation_date,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_cancel_state_change_event(
    conn: Executor,
    *,
    service_order_id: str,
    product_order_id: str,
    cancellation_id: str,
    state: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``CancelServiceOrderStateChangeEvent`` row in the same
    transaction as the cancellation state change."""
    spec = cancel_state_change_spec(
        service_order_id=service_order_id,
        product_order_id=product_order_id,
        cancellation_id=cancellation_id,
        state=state,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_decomposition_failed_event(
    conn: Executor,
    *,
    product_order_id: str,
    failure_report: dict[str, Any],
    correlation_id: str,
) -> OutboxRow:
    """Write the ``DecompositionFailedEvent`` row in the **failure
    transaction** (design §3.4 step 6) — exactly one per failed
    decomposition."""
    spec = decomposition_failed_spec(
        product_order_id=product_order_id, failure_report=failure_report
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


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
