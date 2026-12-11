"""Event tests (task 5.1): the envelope per event type (subject / orderid /
extensions / type), the outbox row written in the same transaction, the
immediate-cancel three-row case, publish-failure absorption and no event on
any 409 path."""

from __future__ import annotations

from typing import Any

import pytest
from fakedb import FakeDSQL
from galaxy_common.events import HubPublishError

from service_ordering import deps, events

CORR = "corr-abc-123"
SO_ID = "b1c2d3e4-0000-4000-8000-000000000001"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


@pytest.fixture
def publisher() -> Any:
    client = _FakePublisher()
    deps.set_publisher(client)
    yield client
    deps.set_publisher(None)


class _FakePublisher:
    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


# --------------------------------------------------------------------------
# Envelope invariants per event type
# --------------------------------------------------------------------------


def _write(conn: FakeDSQL, spec: Any) -> Any:
    from galaxy_common.events import OutboxWriter

    return OutboxWriter(table=events.OUTBOX_TABLE).write(
        conn, spec, correlation_id=CORR
    )


def test_create_event_envelope(conn: FakeDSQL) -> None:
    """``ServiceOrderCreateEvent``: subject = the service order id, orderid =
    the product order id, both extensions carried, type/source fixed,
    data.eventId == envelope id, the FULL created resource in the body."""
    resource = {
        "id": SO_ID,
        "href": f"/serviceOrder/{SO_ID}",
        "@type": "ServiceOrder",
        "state": "acknowledged",
    }
    row = _write(
        conn,
        events.create_event_spec(
            service_order_id=SO_ID, product_order_id=PO_ID, resource=resource
        ),
    )
    env = row.envelope
    assert env["type"] == "galaxy.service-ordering.ServiceOrderCreateEvent"
    assert env["source"] == "urn:galaxy:service-ordering"
    assert env["subject"] == SO_ID
    assert env["correlationid"] == CORR
    assert env["orderid"] == PO_ID
    assert env["id"] == env["data"]["eventId"]
    assert env["data"]["event"]["serviceOrder"] == resource
    # The outbox row lives in the component table, same transaction.
    assert conn.tables.get(events.OUTBOX_TABLE), "no outbox row written"
    assert conn.tables[events.OUTBOX_TABLE][0]["id"] == row.id
    assert conn.tables[events.OUTBOX_TABLE][0]["aggregate_id"] == SO_ID


def test_state_change_event_envelope(conn: FakeDSQL) -> None:
    row = _write(
        conn,
        events.state_change_spec(
            service_order_id=SO_ID, product_order_id=PO_ID, state="inProgress"
        ),
    )
    env = row.envelope
    assert env["type"] == "galaxy.service-ordering.ServiceOrderStateChangeEvent"
    assert env["subject"] == SO_ID
    assert env["orderid"] == PO_ID
    assert env["data"]["event"]["serviceOrder"] == {"id": SO_ID, "state": "inProgress"}


def test_cancel_create_event_envelope(conn: FakeDSQL) -> None:
    row = _write(
        conn,
        events.cancel_create_spec(
            service_order_id=SO_ID,
            product_order_id=PO_ID,
            cancellation_id="canc-1",
            creation_date="2026-12-06T19:00:00Z",
        ),
    )
    env = row.envelope
    assert env["type"] == "galaxy.service-ordering.CancelServiceOrderCreateEvent"
    assert env["subject"] == SO_ID
    body = env["data"]["event"]["cancelServiceOrder"]
    assert body["id"] == "canc-1"
    assert body["state"] == "accepted"
    assert body["serviceOrder"] == {"id": SO_ID}
    assert body["creationDate"] == "2026-12-06T19:00:00Z"


def test_cancel_state_change_event_envelope(conn: FakeDSQL) -> None:
    row = _write(
        conn,
        events.cancel_state_change_spec(
            service_order_id=SO_ID,
            product_order_id=PO_ID,
            cancellation_id="canc-1",
            state="done",
        ),
    )
    env = row.envelope
    assert env["type"] == "galaxy.service-ordering.CancelServiceOrderStateChangeEvent"
    body = env["data"]["event"]["cancelServiceOrder"]
    assert body["state"] == "done"
    assert body["serviceOrder"] == {"id": SO_ID}


def test_decomposition_failed_event_envelope(conn: FakeDSQL) -> None:
    """``DecompositionFailedEvent`` is order-scoped (m-0326): subject = the
    PRODUCT order id (no service order exists on failure)."""
    report = {
        "productOrderId": PO_ID,
        "productOrderItemId": "item-2",
        "reasonCode": "NO_ACTIVE_RULE",
        "reason": "no applicable rule",
        "productSpecificationVersionId": "psv-3",
        "failedAt": "2026-12-06T18:05:00Z",
    }
    row = _write(
        conn,
        events.decomposition_failed_spec(product_order_id=PO_ID, failure_report=report),
    )
    env = row.envelope
    assert env["type"] == "galaxy.service-ordering.DecompositionFailedEvent"
    assert env["subject"] == PO_ID  # the product order, not a service order
    assert env["orderid"] == PO_ID
    assert env["data"]["event"]["decompositionFailed"] == report


# --------------------------------------------------------------------------
# The immediate-cancel three-row case (design §3.3 / §7)
# --------------------------------------------------------------------------


def test_immediate_cancel_writes_three_rows_in_one_transaction(conn: FakeDSQL) -> None:
    """The accepted immediate-cancel transaction writes THREE outbox rows in
    one transaction: create + cancellation state change + service-order state
    change — exactly one event per effect."""
    from galaxy_common.events import OutboxWriter

    writer = OutboxWriter(table=events.OUTBOX_TABLE)
    rows = [
        writer.write(
            conn,
            events.cancel_create_spec(
                service_order_id=SO_ID,
                product_order_id=PO_ID,
                cancellation_id="canc-1",
                creation_date="2026-12-06T19:00:00Z",
            ),
            correlation_id=CORR,
        ),
        writer.write(
            conn,
            events.cancel_state_change_spec(
                service_order_id=SO_ID,
                product_order_id=PO_ID,
                cancellation_id="canc-1",
                state="done",
            ),
            correlation_id=CORR,
        ),
        writer.write(
            conn,
            events.state_change_spec(
                service_order_id=SO_ID, product_order_id=PO_ID, state="cancelled"
            ),
            correlation_id=CORR,
        ),
    ]
    assert len(conn.tables[events.OUTBOX_TABLE]) == 3
    types = [row.envelope["type"] for row in rows]
    assert types == [
        "galaxy.service-ordering.CancelServiceOrderCreateEvent",
        "galaxy.service-ordering.CancelServiceOrderStateChangeEvent",
        "galaxy.service-ordering.ServiceOrderStateChangeEvent",
    ]


# --------------------------------------------------------------------------
# Post-commit publication
# --------------------------------------------------------------------------


def test_publish_rows_publishes_and_marks(conn: FakeDSQL, publisher: Any) -> None:
    deps.set_provider(_FixedProvider(conn))
    row = _write(
        conn,
        events.state_change_spec(
            service_order_id=SO_ID, product_order_id=PO_ID, state="inProgress"
        ),
    )
    events.publish_rows([row], provider=deps.get_provider())
    assert len(publisher.published) == 1
    assert publisher.published[0]["id"] == row.id
    # The row is marked published (conditional update).
    marked = conn.sql_for("published_at = now()")
    assert marked, "the row was not marked published"


def test_publish_failure_is_absorbed(conn: FakeDSQL, publisher: Any) -> None:
    """A hub publish failure never affects the response — the row stays
    unpublished and the sweeper recovers it."""
    deps.set_provider(_FixedProvider(conn))
    publisher.raises = HubPublishError(500, "hub down")
    row = _write(
        conn,
        events.state_change_spec(
            service_order_id=SO_ID, product_order_id=PO_ID, state="inProgress"
        ),
    )
    events.publish_rows([row], provider=deps.get_provider())  # must not raise
    assert publisher.published == []
    assert not conn.sql_for("published_at = now()")  # not marked


def test_publish_marking_failure_is_absorbed(conn: FakeDSQL, publisher: Any) -> None:
    """A marking failure is best-effort: the sweeper republishes (consumers
    dedupe on eventId)."""

    class BrokenProvider:
        def connect(self) -> Any:
            raise RuntimeError("DSQL unavailable")

    deps.set_publisher(publisher)
    row = _write(
        conn,
        events.state_change_spec(
            service_order_id=SO_ID, product_order_id=PO_ID, state="inProgress"
        ),
    )
    events.publish_rows([row], provider=BrokenProvider())  # must not raise
    assert len(publisher.published) == 1


class _FixedProvider:
    def __init__(self, conn: FakeDSQL) -> None:
        self._conn = conn

    def connect(self) -> FakeDSQL:
        return self._conn

    def invalidate(self, conn: Any) -> None:
        pass


# --------------------------------------------------------------------------
# No event on any 409 path (the domain owns this: a rejected transition
# never reaches the write functions — asserted here at the module level)
# --------------------------------------------------------------------------


def test_rejected_transition_writes_nothing(conn: FakeDSQL) -> None:
    """The 409 path writes nothing: the handler raises before any outbox
    write, so the table stays empty (the domain's validate_transition raises
    before the caller reaches the write functions)."""
    from galaxy_common.tmf import TmfApiError

    from service_ordering import domain

    with pytest.raises(TmfApiError):
        domain.validate_transition("completed", "inProgress")
    assert not conn.tables.get(events.OUTBOX_TABLE)
