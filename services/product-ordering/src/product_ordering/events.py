"""Event publication: EventSpec construction and the outbox → publish ordering
(design §7, task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per **successful**
state change (zero for rejected transitions — the 409 path writes nothing).
The outbox row is written **inside the same DSQL transaction** as the state
change (:class:`~galaxy_common.events.OutboxWriter`, ``assert_no_secrets``
before the row), then published right after commit through the hub publish
boundary (ADR-0001) with the dedicated M2M token (:mod:`product_ordering.m2m`).

Publication is **at-least-once**: on ``HubPublishError`` the handler logs and
records a ``PublishFailures`` metric and moves on — the response is unaffected
and the hub sweeper republishes the row (retry ownership is layered,
AGENTS.md §2.4). Consumers dedupe on ``eventId`` (== envelope ``id`` ==
outbox row id).

Envelope invariants (contracts/asyncapi/product-ordering.yaml; hub ruling
m-0025): all five types are **order-scoped** — ``subject`` = the order id,
``orderid`` and ``correlationid`` extensions required, ``source`` =
``urn:galaxy:product-ordering``, ``data.eventId`` == envelope ``id``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import (
    EventSpec,
    OutboxRow,
    OutboxWriter,
)
from galaxy_common.observability import setup_observability
from galaxy_common.outbox import OutboxBinding

from product_ordering import deps

__all__ = [
    "COMPONENT",
    "OUTBOX_TABLE",
    "attribute_value_change_spec",
    "cancel_create_spec",
    "cancel_state_change_spec",
    "create_event_spec",
    "publish_rows",
    "state_change_spec",
    "write_attribute_value_change_event",
    "write_cancel_create_event",
    "write_cancel_state_change_event",
    "write_create_event",
    "write_state_change_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "product-ordering"

#: The component-prefixed outbox table (m-0027/D9 resolution; added to the
#: hub sweeper's ``GALAXY_OUTBOX_TABLES`` registry).
OUTBOX_TABLE = "product_ordering_outbox"

#: The shared post-commit publish tail bound to this component's registry
#: table; the publisher factory (``deps.get_publisher``) is resolved per call
#: (design §A.1 / §D, ADR-0032).
OUTBOX = OutboxBinding(table=OUTBOX_TABLE, publisher=deps.get_publisher)

#: The five event types (contracts/asyncapi/product-ordering.yaml).
PRODUCT_ORDER_CREATE = "ProductOrderCreateEvent"
PRODUCT_ORDER_STATE_CHANGE = "ProductOrderStateChangeEvent"
CANCEL_PRODUCT_ORDER_CREATE = "CancelProductOrderCreateEvent"
CANCEL_PRODUCT_ORDER_STATE_CHANGE = "CancelProductOrderStateChangeEvent"
PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE = "ProductOrderAttributeValueChangeEvent"


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def create_event_spec(*, order_id: str, resource: dict[str, Any]) -> EventSpec:
    """``ProductOrderCreateEvent`` — the **full** accepted order resource
    (so change 5's service-ordering can decompose without a read-back hop).
    The resource carries the server-assigned ``orderClassification`` and, for
    a child order, its ``parentOrderReference`` / ``projectReference`` /
    ``agreementReference`` extensions (design › Workflows › child-order intake
    step 6; task 3.3)."""
    return EventSpec(
        component=COMPONENT,
        event_type=PRODUCT_ORDER_CREATE,
        subject=order_id,
        event={"productOrder": resource},
        order_id=order_id,
    )


def state_change_spec(*, order_id: str, state: str) -> EventSpec:
    """``ProductOrderStateChangeEvent`` — ``{id, state}``."""
    return EventSpec(
        component=COMPONENT,
        event_type=PRODUCT_ORDER_STATE_CHANGE,
        subject=order_id,
        event={"productOrder": {"id": order_id, "state": state}},
        order_id=order_id,
    )


def cancel_create_spec(
    *, order_id: str, cancellation_id: str, creation_date: str
) -> EventSpec:
    """``CancelProductOrderCreateEvent`` — the accepted cancellation."""
    return EventSpec(
        component=COMPONENT,
        event_type=CANCEL_PRODUCT_ORDER_CREATE,
        subject=order_id,
        event={
            "cancelProductOrder": {
                "id": cancellation_id,
                "state": "acknowledged",
                "productOrder": {"id": order_id},
                "creationDate": creation_date,
            }
        },
        order_id=order_id,
    )


def cancel_state_change_spec(
    *, order_id: str, cancellation_id: str, state: str
) -> EventSpec:
    """``CancelProductOrderStateChangeEvent`` — each cancellation state
    change (incl. ``done``)."""
    return EventSpec(
        component=COMPONENT,
        event_type=CANCEL_PRODUCT_ORDER_STATE_CHANGE,
        subject=order_id,
        event={
            "cancelProductOrder": {
                "id": cancellation_id,
                "state": state,
                "productOrder": {"id": order_id},
            }
        },
        order_id=order_id,
    )


def attribute_value_change_spec(
    *,
    order_id: str,
    expected_completion_date: str | None,
    requested_completion_date: str | None,
    changed_fields: Sequence[str],
) -> EventSpec:
    """``ProductOrderAttributeValueChangeEvent`` — the order id, the two
    post-change date values (``None`` when unset) and the date fields the
    merge-patch changed (contract › ProductOrderAttributeValueChangeEventBody).

    Order-scoped: ``subject`` = the order id, ``orderid`` extension populated.
    """
    return EventSpec(
        component=COMPONENT,
        event_type=PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE,
        subject=order_id,
        event={
            "productOrder": {
                "id": order_id,
                "expectedCompletionDate": expected_completion_date,
                "requestedCompletionDate": requested_completion_date,
                "changedFields": list(changed_fields),
            }
        },
        order_id=order_id,
    )


# --------------------------------------------------------------------------
# In-transaction outbox writes
# --------------------------------------------------------------------------


def write_create_event(
    conn: Executor, *, order_id: str, resource: dict[str, Any], correlation_id: str
) -> OutboxRow:
    """Write the ``ProductOrderCreateEvent`` row **inside the caller's
    transaction** (same conn) — acceptance (design §3.4 step 5)."""
    spec = create_event_spec(order_id=order_id, resource=resource)
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_state_change_event(
    conn: Executor, *, order_id: str, state: str, correlation_id: str
) -> OutboxRow:
    """Write the ``ProductOrderStateChangeEvent`` row **inside the caller's
    transaction** — every successful state change, including an umbrella's
    parent roll-up emission (the same event type; design › Events produced)."""
    spec = state_change_spec(order_id=order_id, state=state)
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_attribute_value_change_event(
    conn: Executor,
    *,
    order_id: str,
    expected_completion_date: str | None,
    requested_completion_date: str | None,
    changed_fields: Sequence[str],
    correlation_id: str,
) -> OutboxRow:
    """Write the ``ProductOrderAttributeValueChangeEvent`` row **inside the
    caller's transaction** — one per merge-patch that changed
    ``expectedCompletionDate`` or ``requestedCompletionDate``."""
    spec = attribute_value_change_spec(
        order_id=order_id,
        expected_completion_date=expected_completion_date,
        requested_completion_date=requested_completion_date,
        changed_fields=changed_fields,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_cancel_create_event(
    conn: Executor,
    *,
    order_id: str,
    cancellation_id: str,
    creation_date: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``CancelProductOrderCreateEvent`` row in the cancellation
    acceptance transaction."""
    spec = cancel_create_spec(
        order_id=order_id, cancellation_id=cancellation_id, creation_date=creation_date
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_cancel_state_change_event(
    conn: Executor,
    *,
    order_id: str,
    cancellation_id: str,
    state: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the ``CancelProductOrderStateChangeEvent`` row in the same
    transaction as the cancellation state change."""
    spec = cancel_state_change_spec(
        order_id=order_id, cancellation_id=cancellation_id, state=state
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
    OUTBOX.publish(rows, provider=provider)
