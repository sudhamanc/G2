"""Event publication: EventSpec construction and the outbox → publish ordering.

Exactly one :class:`~galaxy_common.events.EventSpec` per **successful**
lifecycle transition (design §5) — and, since add-reference-data-management,
per successful reference-data create/retirement
(:func:`write_reference_data_event`). The outbox row is written **inside the
same DSQL transaction** as the ``lifecycle_status`` UPDATE (atomic state change
+ event row), then published right after commit through the hub publish boundary
(ADR-0001) with the dedicated M2M token (:mod:`product_catalog.m2m`).

Publication is **at-least-once**: on ``HubPublishError`` the handler logs and
records a ``PublishFailures`` metric and moves on — the 200 is unaffected and
the hub outbox sweeper republishes the row (retry ownership is layered,
AGENTS.md §2.4 — no retry in the API path). Consumers dedupe on ``eventId``
(== envelope ``id`` == outbox row id).

Envelope invariants (contracts/asyncapi/product-catalog.yaml): ``type`` =
``galaxy.product-catalog.ProductSpecificationStateChangeEvent``, ``source`` =
``urn:galaxy:product-catalog``, ``subject`` = the specification **version** id,
``correlationid`` = the acting request's correlation id, **no ``orderid``**
(the event name contains no ``Order``), ``data.eventId`` == envelope ``id``.
"""

from __future__ import annotations

from galaxy_common import db
from galaxy_common.db import ConnectionProvider, Executor
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
)
from galaxy_common.observability import setup_observability

from product_catalog import deps, repository

__all__ = [
    "COMPONENT",
    "EVENT_TYPE",
    "OUTBOX_TABLE",
    "REFERENCE_DATA_EVENT_TYPE",
    "publish_state_change",
    "reference_data_spec",
    "state_change_spec",
    "write_reference_data_event",
    "write_state_change_event",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The publishing component (envelope ``source`` = ``urn:galaxy:<component>``).
COMPONENT = "product-catalog"

#: The TMF event type (envelope ``type`` = ``galaxy.<component>.<event_type>``).
EVENT_TYPE = "ProductSpecificationStateChangeEvent"

#: The component-prefixed outbox table (m-0027/D9 resolution; added to the
#: hub sweeper's ``GALAXY_OUTBOX_TABLES`` registry).
OUTBOX_TABLE = "product_catalog_outbox"

#: The reference-data TMF event type (add-reference-data-management; envelope
#: ``type`` = ``galaxy.product-catalog.ReferenceDataStateChangeEvent``).
REFERENCE_DATA_EVENT_TYPE = "ReferenceDataStateChangeEvent"


def state_change_spec(
    *,
    spec_id: str,
    name: str,
    version: int,
    family_name: str,
    new_status: str,
) -> EventSpec:
    """Build the ``ProductSpecificationStateChangeEvent`` EventSpec.

    ``order_id`` is ``None`` — a non-order event, so the ``orderid`` extension
    is omitted (the hub's order-scoped rule accepts its absence).
    """
    return EventSpec(
        component=COMPONENT,
        event_type=EVENT_TYPE,
        subject=spec_id,
        event={
            "productSpecification": {
                "id": spec_id,
                "name": name,
                "version": version,
                "familyName": family_name,
                "lifecycleStatus": new_status,
            }
        },
        order_id=None,
    )


def write_state_change_event(
    conn: Executor,
    *,
    spec_id: str,
    name: str,
    version: int,
    family_name: str,
    new_status: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the outbox row **inside the caller's transaction** (same conn).

    ``assert_no_secrets`` runs before the row is written (py-common, fail
    closed). Returns the written row (id == envelope ``eventId``) so the caller
    can publish it after commit.
    """
    spec = state_change_spec(
        spec_id=spec_id,
        name=name,
        version=version,
        family_name=family_name,
        new_status=new_status,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def reference_data_spec(
    *,
    entry_id: str,
    type_: str,
    code: str,
    name: str,
    status: str,
) -> EventSpec:
    """Build the ``ReferenceDataStateChangeEvent`` EventSpec (add-reference-data-management).

    Published exactly once per successful create (status ``active``) and
    retirement (status ``retired``); content edits and every rejection publish
    nothing. ``order_id`` is ``None`` — a non-order event, so the ``orderid``
    extension is omitted (the hub's order-scoped rule accepts its absence).
    """
    return EventSpec(
        component=COMPONENT,
        event_type=REFERENCE_DATA_EVENT_TYPE,
        subject=entry_id,
        event={
            "referenceData": {
                "id": entry_id,
                "type": type_,
                "code": code,
                "name": name,
                "status": status,
            }
        },
        order_id=None,
    )


def write_reference_data_event(
    conn: Executor,
    *,
    entry_id: str,
    type_: str,
    code: str,
    name: str,
    status: str,
    correlation_id: str,
) -> OutboxRow:
    """Write the reference-data outbox row **inside the caller's transaction**.

    ``assert_no_secrets`` runs before the row is written (py-common, fail
    closed). Returns the written row (id == envelope ``eventId``) so the caller
    can publish it after commit — the same ordering as
    :func:`write_state_change_event`.
    """
    spec = reference_data_spec(
        entry_id=entry_id,
        type_=type_,
        code=code,
        name=name,
        status=status,
    )
    return OutboxWriter(table=OUTBOX_TABLE).write(
        conn, spec, correlation_id=correlation_id
    )


def publish_state_change(
    row: OutboxRow, *, provider: ConnectionProvider | None
) -> None:
    """Publish the committed row after the transaction; never raise.

    On success the row is marked published with a conditional
    ``UPDATE ... WHERE published_at IS NULL`` (publisher/sweeper races are
    effect-free). On ``HubPublishError`` — or a marking failure — the row stays
    unpublished and the hub sweeper recovers it; the API response is unaffected
    (the transition already committed).
    """
    publisher = deps.get_publisher()
    try:
        publisher.publish(row.envelope)
    except HubPublishError as exc:
        _logger.warning(
            "hub publish failed; the outbox sweeper will recover the row",
            extra={"eventId": row.id, "status": exc.status},
        )
        _metrics.add_metric("PublishFailures", "Count", 1)
        return
    except Exception as exc:  # noqa: BLE001 — a publish failure is never fatal
        _logger.warning(
            "hub publish errored; the outbox sweeper will recover the row",
            extra={"eventId": row.id, "error_type": type(exc).__name__},
        )
        _metrics.add_metric("PublishFailures", "Count", 1)
        return

    def work(conn: Executor) -> None:
        repository.mark_outbox_published(conn, row.id)

    try:
        db.transaction(work, provider=provider)
    except Exception as exc:  # noqa: BLE001 — marking is best-effort
        _logger.warning(
            "outbox publish marking failed; the sweeper will republish (consumers "
            "dedupe on eventId)",
            extra={"eventId": row.id, "error_type": type(exc).__name__},
        )
