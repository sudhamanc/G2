"""Unit tests for umbrella-order decomposition exclusion (task 4.1).

Spec: service-ordering › "Umbrella orders and their revisions are excluded from
decomposition" / MODIFIED "Product orders are decomposed into service orders";
design › Handlers and modules › service-ordering.

Driven through the router (sync entry, moto idempotency), the async consumer
(the ``ProductOrderCreateEvent`` trigger, moto dedupe) and ``decompose_async``
with the in-memory DSQL and the fake product-order / service-catalog clients —
no AWS. Covers:

- an umbrella acceptance event produces no service order, no retrievable
  failure report and no event;
- a revision of an umbrella produces no service order or event;
- the synchronous decomposition trigger for an umbrella (or an umbrella
  revision) is a TMF-shaped 409 naming the reason, with no run recorded;
- a child order decomposes as delivered (service order +
  ``ServiceOrderCreateEvent``);
- a transactional order decomposes as delivered;
- a missing classification (the delivered payload) decomposes as delivered.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import product_order
from galaxy_common.testing import make_api_event
from principals import ORDER_OPERATIONS

from service_ordering import consumer, decomposition, router

BASE = "/tmf-api/serviceOrderingManagement/v5"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"
PRODUCT_ORDER_CREATE = "galaxy.product-ordering.ProductOrderCreateEvent"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _decompose_sync(order_id: str, *, key: str = "k1") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": order_id},
            headers={"Idempotency-Key": key},
        ),
        None,
    )


def _acceptance_record(
    order_id: str,
    *,
    order_classification: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """An SQS record whose EventBridge detail is a ``ProductOrderCreateEvent``
    envelope carrying the accepted order resource (with its classification)."""
    product_order_resource: dict[str, Any] = {
        "id": order_id,
        "state": "acknowledged",
    }
    if order_classification is not None:
        product_order_resource["orderClassification"] = order_classification
    detail = {
        "type": PRODUCT_ORDER_CREATE,
        "source": "urn:galaxy:product-ordering",
        "subject": order_id,
        "correlationid": "corr-exclusion-1",
        "orderid": order_id,
        "data": {
            "eventId": event_id or str(uuid.uuid4()),
            "eventType": "ProductOrderCreateEvent",
            "correlationId": "corr-exclusion-1",
            "event": {"productOrder": product_order_resource},
        },
    }
    return {
        "messageId": str(uuid.uuid4()),
        "body": json.dumps({"detail": detail}),
        "attributes": {"approximateReceiveCount": "1"},
    }


def _sqs_event(*records: dict[str, Any]) -> dict[str, Any]:
    return {"Records": list(records)}


def _get_decomposition_run(as_caller: Any, order_id: str) -> dict[str, Any]:
    return router.handler(
        make_api_event(method="GET", path=f"{BASE}/decomposition/{order_id}"),
        None,
    )


# ==========================================================================
# Async entry — acceptance event excluded
# ==========================================================================


def test_umbrella_acceptance_event_produces_no_service_order_failure_report_or_event(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_dedupe: Any,
) -> None:
    """Spec scenario: an umbrella order produces no service orders. Its
    acceptance event is consumed → no service order created, no decomposition
    failure report retrievable and no decomposition or failure event published."""
    as_caller(ORDER_OPERATIONS)
    product_orders.orders[PO_ID] = product_order(PO_ID, orderClassification="umbrella")
    record = _acceptance_record(PO_ID, order_classification="umbrella")
    result = consumer.handler(_sqs_event(record), None)
    assert result["batchItemFailures"] == []
    # No service order, no run row (so no failure report), no event.
    assert dsql.tables.get("service_order", []) == []
    assert dsql.tables.get("decomposition_run", []) == []
    assert publisher.published == []
    # The consumer decided from the event's classification — no order read.
    assert product_orders.calls == []
    # No retrievable failure report: GET /decomposition/{po-u} is 404 (the
    # policy stand-in allows the collection gate; the real VP client is never
    # reached and the missing run is not a 503).
    fetched = _get_decomposition_run(as_caller, PO_ID)
    assert fetched["statusCode"] == 404
    assert len(vp.calls) == 1
    assert vp.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"


def test_revision_of_an_umbrella_produces_no_service_order_or_event(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_dedupe: Any,
) -> None:
    """Spec scenario: a revision of an umbrella order produces no service
    orders. The revision's acceptance event is consumed → no service order for
    the revision or the original, no failure report, no event."""
    as_caller(ORDER_OPERATIONS)
    revision_id = "a1b2c3d4-0000-4000-8000-0000000000a1"
    product_orders.orders[revision_id] = product_order(
        revision_id,
        orderClassification="umbrellaRevision",
        order_relationship=[{"id": PO_ID, "relationshipType": "supplements"}],
    )
    record = _acceptance_record(revision_id, order_classification="umbrellaRevision")
    result = consumer.handler(_sqs_event(record), None)
    assert result["batchItemFailures"] == []
    assert dsql.tables.get("service_order", []) == []
    assert dsql.tables.get("decomposition_run", []) == []
    assert publisher.published == []
    assert product_orders.calls == []
    fetched = _get_decomposition_run(as_caller, revision_id)
    assert fetched["statusCode"] == 404
    assert len(vp.calls) == 1
    assert vp.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"


def test_async_entry_skips_umbrella_from_the_current_order_when_event_omits_classification(
    dsql: Any, publisher: Any, product_orders: Any, catalog: Any
) -> None:
    """Event-as-trigger (ADR-0015): when the event omits the classification,
    the current order read still excludes an umbrella from decomposition."""
    product_orders.orders[PO_ID] = product_order(PO_ID, orderClassification="umbrella")
    result = decomposition.decompose_async(PO_ID, correlation_id="c1")
    assert result.outcome == "excluded"
    assert result.response is None
    assert dsql.tables.get("decomposition_run", []) == []
    assert dsql.tables.get("service_order", []) == []
    assert publisher.published == []


# ==========================================================================
# Sync entry — refused with a TMF-shaped 409
# ==========================================================================


@pytest.mark.parametrize("classification", ["umbrella", "umbrellaRevision"])
def test_sync_decomposition_trigger_for_an_umbrella_is_409_with_no_run(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
    classification: str,
) -> None:
    """Spec scenario: a synchronous decomposition trigger for an umbrella
    order is refused → 409 TMF-shaped error body naming the reason, no service
    order and no decomposition run recorded."""
    as_caller(ORDER_OPERATIONS)
    order_id = (
        PO_ID
        if classification == "umbrella"
        else "a1b2c3d4-0000-4000-8000-0000000000a2"
    )
    product_orders.orders[order_id] = product_order(
        order_id, orderClassification=classification
    )
    result = _decompose_sync(order_id)
    assert result["statusCode"] == 409
    body = _body(result)
    # TMF Error shape: code + reason required, message names the reason.
    assert body["code"] == "409"
    assert body["reason"] == "DecompositionExcluded"
    assert body["status"] == "409"
    assert classification in body["message"]
    assert "excluded from decomposition" in body["message"]
    # No run recorded, no service order, no event (nothing stored).
    assert dsql.tables.get("decomposition_run", []) == []
    assert dsql.tables.get("service_order", []) == []
    assert publisher.published == []
    fetched = _get_decomposition_run(as_caller, order_id)
    assert fetched["statusCode"] == 404


# ==========================================================================
# Delivered decomposition chain preserved
# ==========================================================================


def test_child_order_decomposes_as_delivered(
    dsql: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_dedupe: Any,
) -> None:
    """Spec scenario: a child order decomposes as delivered — the acceptance
    event creates a service order for it and publishes a
    ``ServiceOrderCreateEvent``."""
    child_id = "a1b2c3d4-0000-4000-8000-0000000000c1"
    product_orders.orders[child_id] = product_order(
        child_id, orderClassification="child"
    )
    record = _acceptance_record(child_id, order_classification="child")
    result = consumer.handler(_sqs_event(record), None)
    assert result["batchItemFailures"] == []
    assert len(dsql.tables["service_order"]) == 1
    assert dsql.tables["service_order"][0]["product_order_id"] == child_id
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == "galaxy.service-ordering.ServiceOrderCreateEvent"
    assert envelope["orderid"] == child_id


def test_transactional_order_decomposes_as_delivered(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """A transactional order keeps the delivered decomposition chain: 201, a
    service order and one ``ServiceOrderCreateEvent``."""
    as_caller(ORDER_OPERATIONS)
    order_id = "a1b2c3d4-0000-4000-8000-0000000000e1"
    product_orders.orders[order_id] = product_order(
        order_id, orderClassification="transactional"
    )
    result = _decompose_sync(order_id)
    assert result["statusCode"] == 201
    assert _body(result)["state"] == "acknowledged"
    assert len(dsql.tables["service_order"]) == 1
    assert dsql.tables["service_order"][0]["product_order_id"] == order_id
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.service-ordering.ServiceOrderCreateEvent"
    )
    assert publisher.published[0]["orderid"] == order_id


def test_missing_classification_decomposes_as_a_delivered_order(
    dsql: Any,
    publisher: Any,
    product_orders: Any,
    catalog: Any,
    moto_dedupe: Any,
) -> None:
    """Backward compatibility: a ``ProductOrderCreateEvent`` without
    ``orderClassification`` (the delivered payload) is a delivered order and
    decomposes."""
    product_orders.orders[PO_ID] = product_order(PO_ID)  # no classification
    record = _acceptance_record(PO_ID, order_classification=None)
    result = consumer.handler(_sqs_event(record), None)
    assert result["batchItemFailures"] == []
    assert len(dsql.tables["service_order"]) == 1
    assert len(publisher.published) == 1
    assert publisher.published[0]["orderid"] == PO_ID
    assert (
        publisher.published[0]["type"]
        == "galaxy.service-ordering.ServiceOrderCreateEvent"
    )
