"""Unit tests for :mod:`product_ordering.events` (task 5.1).

Covers the envelope per event type (subject / extensions / type), the
outbox row written **in the same transaction** as the state change, the
immediate-cancel three-row case, publish-failure absorption and no event on
any 409 path.
"""

from __future__ import annotations

import uuid
from typing import Any

from galaxy_common.events import HubPublishError, build_envelope
from galaxy_common.testing import make_api_event
from product_ordering_fakedb import FakeDSQL

from product_ordering import deps, events, router

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
BASE = "/tmf-api/productOrderingManagement/v5"


# --------------------------------------------------------------------------
# Envelope construction (pure)
# --------------------------------------------------------------------------


def test_create_event_envelope() -> None:
    spec = events.create_event_spec(
        order_id=ORDER_ID, resource={"id": ORDER_ID, "state": "acknowledged"}
    )
    assert spec.component == "product-ordering"
    assert spec.event_type == "ProductOrderCreateEvent"
    assert spec.subject == ORDER_ID
    assert spec.order_id == ORDER_ID
    envelope = build_envelope(spec, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderCreateEvent"
    assert envelope["source"] == "urn:galaxy:product-ordering"
    assert envelope["subject"] == ORDER_ID
    assert envelope["orderid"] == ORDER_ID
    assert envelope["correlationid"] == "corr-1"
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["event"]["productOrder"]["id"] == ORDER_ID


def test_state_change_event_envelope() -> None:
    spec = events.state_change_spec(order_id=ORDER_ID, state="inProgress")
    envelope = build_envelope(spec, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderStateChangeEvent"
    assert envelope["subject"] == ORDER_ID
    assert envelope["orderid"] == ORDER_ID
    assert envelope["data"]["event"]["productOrder"] == {
        "id": ORDER_ID,
        "state": "inProgress",
    }


def test_cancel_event_envelopes() -> None:
    create = events.cancel_create_spec(
        order_id=ORDER_ID,
        cancellation_id="c-1",
        creation_date="2026-12-06T19:00:00+00:00",
    )
    envelope = build_envelope(create, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.product-ordering.CancelProductOrderCreateEvent"
    assert envelope["subject"] == ORDER_ID  # order-scoped, even for cancellations
    assert envelope["orderid"] == ORDER_ID
    body = envelope["data"]["event"]["cancelProductOrder"]
    assert body["id"] == "c-1"
    assert body["state"] == "acknowledged"
    assert body["productOrder"] == {"id": ORDER_ID}

    change = events.cancel_state_change_spec(
        order_id=ORDER_ID, cancellation_id="c-1", state="done"
    )
    envelope = build_envelope(change, correlation_id="corr-1")
    assert (
        envelope["type"] == "galaxy.product-ordering.CancelProductOrderStateChangeEvent"
    )
    assert envelope["data"]["event"]["cancelProductOrder"]["state"] == "done"


# --------------------------------------------------------------------------
# Outbox rows in the same transaction
# --------------------------------------------------------------------------


def test_outbox_row_written_in_the_same_transaction() -> None:
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn, order_id=ORDER_ID, state="inProgress", correlation_id="corr-1"
    )
    # The row is in the outbox table on the SAME connection (same transaction).
    outbox = conn.tables["product_ordering_outbox"]
    assert len(outbox) == 1
    assert outbox[0]["id"] == row.id
    payload = outbox[0]["payload"]
    assert payload["id"] == row.id  # row id == envelope eventId
    assert payload["subject"] == ORDER_ID


def test_immediate_cancel_writes_three_rows_in_one_transaction() -> None:
    conn = FakeDSQL()
    rows = [
        events.write_cancel_create_event(
            conn,
            order_id=ORDER_ID,
            cancellation_id="c-1",
            creation_date="2026-12-06T19:00:00+00:00",
            correlation_id="corr-1",
        ),
        events.write_cancel_state_change_event(
            conn,
            order_id=ORDER_ID,
            cancellation_id="c-1",
            state="done",
            correlation_id="corr-1",
        ),
        events.write_state_change_event(
            conn, order_id=ORDER_ID, state="cancelled", correlation_id="corr-1"
        ),
    ]
    outbox = conn.tables["product_ordering_outbox"]
    assert len(outbox) == 3
    types = [row["payload"]["type"] for row in outbox]  # fakedb parses jsonb on write
    assert types == [
        "galaxy.product-ordering.CancelProductOrderCreateEvent",
        "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        "galaxy.product-ordering.ProductOrderStateChangeEvent",
    ]
    assert len(rows) == 3


# --------------------------------------------------------------------------
# Publish ordering (failure absorbed)
# --------------------------------------------------------------------------


class _RecordingPublisher:
    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class _Provider:
    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def connect(self) -> Any:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


def test_publish_marks_rows_published() -> None:
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn, order_id=ORDER_ID, state="inProgress", correlation_id="corr-1"
    )
    deps.set_publisher(_RecordingPublisher())
    events.publish_rows([row], provider=_Provider(conn))
    assert conn.tables["product_ordering_outbox"][0]["published_at"] is not None


def test_publish_failure_is_absorbed() -> None:
    """A hub publish failure never raises — the row stays unpublished and the
    sweeper recovers it (the response is unaffected)."""
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn, order_id=ORDER_ID, state="inProgress", correlation_id="corr-1"
    )
    deps.set_publisher(_RecordingPublisher(raises=HubPublishError(500, "hub down")))
    # Must not raise.
    events.publish_rows([row], provider=_Provider(conn))
    # The row stays unpublished for the sweeper.
    assert conn.tables["product_ordering_outbox"][0].get("published_at") is None


def test_no_event_on_a_rejected_transition(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    """The 409 path writes nothing: a report from a final state produces no
    outbox row and no publish."""
    from product_ordering_principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": None,
                "state": "completed",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder/{order_id}/fulfillmentStatusReport",
            headers={"Idempotency-Key": "key-1"},
            body={"signal": "firstActivity"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert dsql.tables.get("product_ordering_outbox", []) == []
    assert publisher.published == []
