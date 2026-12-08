"""Event publication: EventSpec construction and the outbox → publish ordering
(design §8, D9 — task 5.1).

Exactly **one** :class:`~galaxy_common.events.EventSpec` per **successful**
state change (zero for rejected transitions — the 400/409 paths write
nothing; retries within ``sent`` emit nothing — the state does not change;
``not-billable`` publishes nothing). The outbox row is written **inside the
same DSQL transaction** as the state change (:class:`OutboxWriter`,
``assert_no_secrets`` before the row), then published right after commit
through the hub publish boundary (ADR-0001) with the dedicated M2M token
(:mod:`billing_bridge.m2m`).

Publication is **at-least-once**: on ``HubPublishError`` the handler logs and
records a ``PublishFailures`` metric and moves on — the response is unaffected
and the hub sweeper republishes the row (retry ownership is layered,
AGENTS.md §2.4). Consumers dedupe on ``eventId`` (== envelope ``id`` ==
outbox row id).

Envelope invariants (contracts/asyncapi/billing-bridge.yaml): both types are
**order-scoped** — ``orderid`` and ``correlationid`` extensions required,
``source`` = ``urn:galaxy:billing-bridge``; ``subject`` = the instruction id
(``BillingInstructionStateChangeEvent``) or the order item id
(``CustomerBillStateChangeEvent``); ``data.eventId`` == envelope ``id``.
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

from billing_bridge import deps, repository

__all__ = [
    "BILLING_INSTRUCTION_STATE_CHANGE",
    "COMPONENT",
    "CUSTOMER_BILL_STATE_CHANGE",
    "OUTBOX_TABLE",
    "confirmation_specs",
    "publish_rows",
    "state_change_spec",
    "write_confirmation_events",
    "write_state_change_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "billing-bridge"

#: The component-prefixed outbox table (m-0027/D9 resolution; added to the
#: hub sweeper's ``GALAXY_OUTBOX_TABLES`` registry).
OUTBOX_TABLE = "billing_bridge_outbox"

#: The two event types (contracts/asyncapi/billing-bridge.yaml).
BILLING_INSTRUCTION_STATE_CHANGE = "BillingInstructionStateChangeEvent"
CUSTOMER_BILL_STATE_CHANGE = "CustomerBillStateChangeEvent"


# --------------------------------------------------------------------------
# EventSpec construction (pure)
# --------------------------------------------------------------------------


def state_change_spec(
    *,
    instruction: dict[str, Any],
    state: str,
    last_error: str | None = None,
    confirmed_at: str | None = None,
) -> EventSpec:
    """``BillingInstructionStateChangeEvent`` — every committed instruction
    transition (accepted, sent, confirmed, failed, cancelled). ``subject`` =
    the instruction id; the body is the instruction subset the contract names
    (``lastError`` on ``failed``, ``confirmedAt`` on ``confirmed``)."""
    body: dict[str, Any] = {
        "id": instruction["id"],
        "kind": instruction["kind"],
        "state": state,
        "orderId": instruction["order_id"],
        "orderItemId": instruction["order_item_id"],
        "billingAccountId": instruction["billing_account_id"],
        "attempts": instruction["attempts"],
    }
    if instruction.get("external_charge_ref"):
        body["externalRef"] = instruction["external_charge_ref"]
    if last_error:
        body["lastError"] = last_error
    if confirmed_at:
        body["confirmedAt"] = confirmed_at
    return EventSpec(
        component=COMPONENT,
        event_type=BILLING_INSTRUCTION_STATE_CHANGE,
        subject=str(instruction["id"]),
        event={"billingInstruction": body},
        order_id=str(instruction["order_id"]),
    )


def confirmation_specs(
    *,
    instruction: dict[str, Any],
    state_entry_id: str,
    previous_state: str,
    new_state: str,
    confirmed_at: str,
    external_charge_ref: str | None = None,
) -> tuple[EventSpec, EventSpec]:
    """The confirmation transaction's **two** event specs: the instruction
    state change (``confirmed``) and the TMF678 ``CustomerBillStateChangeEvent``
    (the confirmed billing-state change). The customer-bill envelope's
    ``subject`` is the **order item** id (the affected resource)."""
    instruction_spec = state_change_spec(
        instruction=instruction, state="confirmed", confirmed_at=confirmed_at
    )
    bill_body: dict[str, Any] = {
        "id": state_entry_id,
        "productOrderItem": str(instruction["order_item_id"]),
        "billingAccount": str(instruction["billing_account_id"]),
        "state": new_state,
        "previousState": previous_state,
        "confirmedAt": confirmed_at,
    }
    if external_charge_ref:
        bill_body["externalChargeRef"] = external_charge_ref
    bill_spec = EventSpec(
        component=COMPONENT,
        event_type=CUSTOMER_BILL_STATE_CHANGE,
        subject=str(instruction["order_item_id"]),
        event={"customerBill": bill_body},
        order_id=str(instruction["order_id"]),
    )
    return instruction_spec, bill_spec


# --------------------------------------------------------------------------
# In-transaction outbox writes
# --------------------------------------------------------------------------


def write_state_change_event(
    conn: Executor,
    *,
    instruction: dict[str, Any],
    state: str,
    correlation_id: str,
    last_error: str | None = None,
    confirmed_at: str | None = None,
) -> OutboxRow:
    """Write the ``BillingInstructionStateChangeEvent`` row **inside the
    caller's transaction** — every successful state change."""
    spec = state_change_spec(
        instruction=instruction,
        state=state,
        last_error=last_error,
        confirmed_at=confirmed_at,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def write_confirmation_events(
    conn: Executor,
    *,
    instruction: dict[str, Any],
    state_entry_id: str,
    previous_state: str,
    new_state: str,
    confirmed_at: str,
    external_charge_ref: str | None,
    correlation_id: str,
) -> list[OutboxRow]:
    """Write the confirmation transaction's **two** outbox rows (the
    instruction state change + the customer-bill state change) in one
    transaction — exactly one event per effect."""
    instruction_spec, bill_spec = confirmation_specs(
        instruction=instruction,
        state_entry_id=state_entry_id,
        previous_state=previous_state,
        new_state=new_state,
        confirmed_at=confirmed_at,
        external_charge_ref=external_charge_ref,
    )
    writer = OutboxWriter(table=OUTBOX_TABLE)
    return [
        writer.write(conn, instruction_spec, correlation_id=correlation_id),
        writer.write(conn, bill_spec, correlation_id=correlation_id),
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
