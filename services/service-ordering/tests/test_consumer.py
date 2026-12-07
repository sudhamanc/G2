"""Unit tests for the async consumer (task 6.1).

Driven with the in-memory DSQL, the moto dedupe table and the fake
product-order / service-catalog clients — no AWS. Covers the spec scenarios:
the acceptance event triggers decomposition asynchronously, a duplicate
acceptance event creates no duplicates, the dedupe claim/release mechanics and
the transient/permanent classification (503/OCC/500 transient → release claim
+ batch item failure; permanent → ack).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from conftest import product_order
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from service_ordering import consumer

PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"


def _record(
    event_type: str,
    *,
    event_id: str | None = None,
    orderid: str = PO_ID,
    correlationid: str = "corr-1",
    message_id: str | None = None,
) -> dict[str, Any]:
    """An SQS record whose body is the EventBridge event JSON whose ``detail``
    is the CloudEvents envelope (the design §6 message contract)."""
    detail = {
        "type": event_type,
        "source": "urn:galaxy:product-ordering",
        "subject": orderid,
        "correlationid": correlationid,
        "orderid": orderid,
        "data": {
            "eventId": event_id or str(uuid.uuid4()),
            "eventType": event_type.split(".")[-1],
        },
    }
    return {
        "messageId": message_id or str(uuid.uuid4()),
        "body": json.dumps({"detail": detail}),
        "attributes": {"approximateReceiveCount": "1"},
    }


def _sqs_event(*records: dict[str, Any]) -> dict[str, Any]:
    return {"Records": list(records)}


PRODUCT_ORDER_CREATE = "galaxy.product-ordering.ProductOrderCreateEvent"
CANCEL_PRODUCT_ORDER_CREATE = "galaxy.product-ordering.CancelProductOrderCreateEvent"
PRODUCT_ORDER_STATE_CHANGE = "galaxy.product-ordering.ProductOrderStateChangeEvent"


# ==========================================================================
# Acceptance event triggers decomposition asynchronously
# ==========================================================================


def test_acceptance_event_triggers_decomposition_asynchronously(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """The spec scenario: the acceptance event is consumed → the service
    orders for the product order are created and a ServiceOrderCreateEvent is
    published."""
    product_orders.orders[PO_ID] = product_order(PO_ID)
    result = consumer.handler(
        _sqs_event(_record(PRODUCT_ORDER_CREATE, orderid=PO_ID)), None
    )
    assert result["batchItemFailures"] == []
    assert len(dsql.tables["service_order"]) == 1
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.service-ordering.ServiceOrderCreateEvent"
    )


def test_duplicate_acceptance_event_creates_no_duplicates(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """The spec scenario: the same acceptance event delivered again (same
    eventId) is deduped — the set is unchanged, no further create event."""
    product_orders.orders[PO_ID] = product_order(PO_ID)
    event_id = str(uuid.uuid4())
    first = consumer.handler(
        _sqs_event(_record(PRODUCT_ORDER_CREATE, event_id=event_id)), None
    )
    assert first["batchItemFailures"] == []
    assert len(dsql.tables["service_order"]) == 1
    # Redelivery with the SAME eventId → the dedupe claim exists → skip.
    second = consumer.handler(
        _sqs_event(_record(PRODUCT_ORDER_CREATE, event_id=event_id)), None
    )
    assert second["batchItemFailures"] == []
    assert len(dsql.tables["service_order"]) == 1  # unchanged
    assert len(publisher.published) == 1  # no further event


def test_redelivered_event_with_new_event_id_resolves_to_original_run(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """A redelivery with a NEW eventId (past the 7-day TTL) re-runs the
    handler and resolves to the original run by the UNIQUE guard — no second
    set (the fake DSQL does not enforce UNIQUE, so the violation the second
    trigger hits is forced)."""
    product_orders.orders[PO_ID] = product_order(PO_ID)
    consumer.handler(_sqs_event(_record(PRODUCT_ORDER_CREATE)), None)
    assert len(dsql.tables["service_order"]) == 1
    # A different eventId (the dedupe claim does not match) → the handler
    # re-runs → the unique guard resolves to the original run.
    dsql._unique_violation_on = "INSERT INTO decomposition_run"
    try:
        consumer.handler(_sqs_event(_record(PRODUCT_ORDER_CREATE)), None)
    finally:
        dsql._unique_violation_on = None
    assert len(dsql.tables["service_order"]) == 1  # still one set
    assert len(publisher.published) == 1  # no second event


# ==========================================================================
# Cancellation propagation
# ==========================================================================


def test_cancellation_event_propagates(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    product_orders.orders[PO_ID] = product_order(PO_ID)
    # First decompose so a service order exists.
    consumer.handler(_sqs_event(_record(PRODUCT_ORDER_CREATE)), None)
    assert dsql.tables["service_order"][0]["state"] == "acknowledged"
    # The cancellation event propagates.
    result = consumer.handler(_sqs_event(_record(CANCEL_PRODUCT_ORDER_CREATE)), None)
    assert result["batchItemFailures"] == []
    assert dsql.tables["service_order"][0]["state"] == "cancelled"


# ==========================================================================
# State-change events: deduped and logged, no behavior
# ==========================================================================


def test_state_change_event_is_logged_without_behavior(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    result = consumer.handler(_sqs_event(_record(PRODUCT_ORDER_STATE_CHANGE)), None)
    assert result["batchItemFailures"] == []
    assert dsql.tables.get("service_order", []) == []  # no decomposition
    assert publisher.published == []  # no events


# ==========================================================================
# TM-SO-02: non-UUID orderid is permanent
# ==========================================================================


def test_non_uuid_orderid_is_permanent_ack(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """A non-UUID orderid extension is permanent (log + ack, no redelivery;
    the message can never become valid)."""
    result = consumer.handler(
        _sqs_event(_record(PRODUCT_ORDER_CREATE, orderid="../admin")), None
    )
    assert result["batchItemFailures"] == []  # acked, not a batch failure
    assert product_orders.calls == []  # no outbound call
    assert dsql.tables.get("service_order", []) == []


# ==========================================================================
# Classification: transient vs permanent
# ==========================================================================


def test_transient_catalog_failure_releases_claim_and_fails_batch_item(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """A 503 dependency failure is transient: the dedupe claim is released
    (a post-fix redrive reprocesses) and the message is a batch item failure
    (→ SQS redelivery → DLQ after 5)."""
    product_orders.orders[PO_ID] = product_order(PO_ID)
    catalog.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
    )
    record = _record(PRODUCT_ORDER_CREATE)
    result = consumer.handler(_sqs_event(record), None)
    assert result["batchItemFailures"] == [{"itemIdentifier": record["messageId"]}]
    assert dsql.tables.get("service_order", []) == []  # nothing stored
    # The claim was released (the dedupe table is empty again).
    import boto3

    ddb = boto3.client("dynamodb", region_name="us-east-2")
    scanned = ddb.scan(TableName="galaxy-event-dedupe-test")
    assert scanned.get("Count", 0) == 0


def test_committed_business_failure_is_permanent_ack(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """A business decomposition failure (400-class) is a committed result —
    the consumer acks it (no batch item failure); the run row + event are
    durable."""
    from conftest import RULELESS_PSV_ID, evaluation_result

    order = product_order(PO_ID)
    order["productOrderItem"][0]["product"]["productSpecification"]["id"] = (
        RULELESS_PSV_ID
    )
    product_orders.orders[PO_ID] = order
    catalog.evaluations[RULELESS_PSV_ID] = evaluation_result(
        "NO_ACTIVE_RULE", psv_id=RULELESS_PSV_ID
    )
    result = consumer.handler(_sqs_event(_record(PRODUCT_ORDER_CREATE)), None)
    assert result["batchItemFailures"] == []  # acked
    # The failure is durable.
    assert dsql.tables["decomposition_run"][0]["status"] == "failed"
    assert len(publisher.published) == 1  # one DecompositionFailedEvent
    assert (
        publisher.published[0]["type"]
        == "galaxy.service-ordering.DecompositionFailedEvent"
    )


def test_unexpected_error_is_transient(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """An unexpected (non-TMF) error is transient: batch item failure."""
    product_orders.orders[PO_ID] = product_order(PO_ID)
    product_orders.raises = RuntimeError("unexpected")
    record = _record(PRODUCT_ORDER_CREATE)
    result = consumer.handler(_sqs_event(record), None)
    assert result["batchItemFailures"] == [{"itemIdentifier": record["messageId"]}]


def test_malformed_message_is_permanent_ack(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """A malformed message body is permanent (log + ack — retrying cannot
    help)."""
    record = {"messageId": "m1", "body": "not-json", "attributes": {}}
    result = consumer.handler(_sqs_event(record), None)
    assert result["batchItemFailures"] == []


def test_batch_isolates_failures(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any, moto_dedupe: Any
) -> None:
    """One bad message does not redeliver the whole batch: the good message
    is processed (its effect committed), the transiently-failing one is
    reported as a batch item failure (→ redelivery → DLQ)."""
    good_order = PO_ID
    bad_order = "a1b2c3d4-0000-4000-8000-000000000009"
    product_orders.orders[good_order] = product_order(good_order)
    # The bad order's read fails transiently (503) — only that message.
    product_orders.raises_for[bad_order] = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
    )
    good = _record(PRODUCT_ORDER_CREATE, orderid=good_order)
    bad = _record(PRODUCT_ORDER_CREATE, orderid=bad_order)
    result = consumer.handler(_sqs_event(good, bad), None)
    assert len(dsql.tables["service_order"]) == 1  # the good one processed
    assert result["batchItemFailures"] == [{"itemIdentifier": bad["messageId"]}]
