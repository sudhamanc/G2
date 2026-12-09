"""Unit tests for the cancellation handlers (task 4.5).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: cancel an in-flight order (pendingCancellation → confirm →
cancelled), cancel a completed order rejected, immediate cancel of an
acknowledged order (three events), cancellation waits for confirmation, and
the work-past-PONR reporting.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_ordering_principals import ORDER_OPERATIONS

from product_ordering import router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
CANCEL = f"{BASE}/cancelProductOrder"


@pytest.fixture(autouse=True)
def _idempotency_table(moto_table: Any) -> Any:
    """Every command in these suites is idempotency-wrapped; give them all
    the moto-backed table."""
    return moto_table


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_order(dsql: Any, *, state: str) -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": None,
                "state": state,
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
    return order_id


def _cancel(order_id: str, *, key: str = "key-1") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=CANCEL,
            headers={"Idempotency-Key": key},
            body={
                "@type": "CancelProductOrder",
                "productOrder": {"@type": "ProductOrderRef", "id": order_id},
                "cancellationReason": "Customer withdrew the request",
            },
        ),
        None,
    )


def _report(
    order_id: str, payload: dict[str, Any], *, key: str = "key-r"
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
            headers={"Idempotency-Key": key},
            body=payload,
        ),
        None,
    )


# ==========================================================================
# Cancel an in-flight order
# ==========================================================================


def test_cancel_in_flight_order(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["state"] == "acknowledged"
    assert body["productOrder"]["id"] == order_id
    assert result["headers"]["x-productorderstate"] == "pendingCancellation"
    assert result["headers"]["location"].endswith(body["id"])
    # The order moved to pendingCancellation.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{order_id}"), None
    )
    assert _body(get)["state"] == "pendingCancellation"
    # Three events in one transaction: create + cancellation state change +
    # order state change.
    types = [envelope["type"] for envelope in publisher.published]
    assert types == [
        "galaxy.product-ordering.CancelProductOrderCreateEvent",
        "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        "galaxy.product-ordering.ProductOrderStateChangeEvent",
    ]
    # All order-scoped.
    for envelope in publisher.published:
        assert envelope["subject"] == order_id
        assert envelope["orderid"] == order_id


def test_cancellation_waits_for_confirmation_then_cancelled(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    publisher.published.clear()
    # The order remains pendingCancellation until downstream confirms.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{order_id}"), None
    )
    assert _body(get)["state"] == "pendingCancellation"
    # The confirmation report moves it to cancelled.
    result = _report(order_id, {"signal": "cancellationConfirmed"})
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "cancelled"
    types = [envelope["type"] for envelope in publisher.published]
    assert "galaxy.product-ordering.ProductOrderStateChangeEvent" in types
    assert "galaxy.product-ordering.CancelProductOrderStateChangeEvent" in types
    # The cancellation record is done with an effective date.
    cancellation = dsql.tables["product_order_cancellation"][0]
    assert cancellation["state"] == "done"
    assert cancellation["effective_cancellation_date"] is not None


def test_work_must_stop_then_assessment_complete(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    result = _report(order_id, {"signal": "workMustStop"}, key="key-w")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "assessingCancellation"
    result = _report(order_id, {"signal": "assessmentComplete"}, key="key-a")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "pendingCancellation"


# ==========================================================================
# Guards
# ==========================================================================


def test_cancel_completed_order_is_rejected(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="completed")
    result = _cancel(order_id)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    # State unchanged, no event.
    assert dsql.tables["product_order"][0]["state"] == "completed"
    assert publisher.published == []


def test_cancel_with_active_cancellation_is_rejected(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    result = _cancel(order_id, key="key-2")
    assert result["statusCode"] == 409
    assert "active cancellation" in _body(result)["message"]


def test_cancel_unknown_order_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _cancel(str(uuid.uuid4()))
    assert result["statusCode"] == 404


# ==========================================================================
# Immediate cancel (no fulfillment work)
# ==========================================================================


def test_immediate_cancel_of_acknowledged_order(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    assert result["headers"]["x-productorderstate"] == "cancelled"
    # The order reached cancelled immediately.
    assert dsql.tables["product_order"][0]["state"] == "cancelled"
    # Three outbox rows in one transaction: create + done + order state change.
    types = [envelope["type"] for envelope in publisher.published]
    assert types == [
        "galaxy.product-ordering.CancelProductOrderCreateEvent",
        "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        "galaxy.product-ordering.ProductOrderStateChangeEvent",
    ]
    cancel_state = publisher.published[1]["data"]["event"]["cancelProductOrder"]
    assert cancel_state["state"] == "done"
    # The cancellation record is done with an effective date.
    cancellation = dsql.tables["product_order_cancellation"][0]
    assert cancellation["state"] == "done"
    assert cancellation["effective_cancellation_date"] is not None


# ==========================================================================
# Work past PONR — reported, not silently dropped
# ==========================================================================


def test_work_past_ponr_is_reported_not_dropped(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _cancel(order_id)
    publisher.published.clear()
    # A cancellationConfirmed report carrying pastPONR does NOT transition.
    result = _report(
        order_id,
        {
            "signal": "cancellationConfirmed",
            "pastPONR": True,
            "pastPonrDetails": {
                "reportedBy": "cosmos-simulator",
                "details": "crew dispatched",
            },
        },
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "pendingCancellation"
    # The fact is attached to the cancellation record and retrievable.
    cancellation = dsql.tables["product_order_cancellation"][0]
    assert cancellation["ponr_report"]["pastPONR"] is True
    assert cancellation["ponr_report"]["reportedBy"] == "cosmos-simulator"
    cancel_id = cancellation["id"]
    get = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancel_id}"), None
    )
    assert get["statusCode"] == 200
    assert _body(get)["pastPonrReport"]["pastPONR"] is True
    # No order state-change event (the order did not move).
    types = [envelope["type"] for envelope in publisher.published]
    assert "galaxy.product-ordering.ProductOrderStateChangeEvent" not in types


def test_past_ponr_without_active_cancellation_is_409(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _report(order_id, {"signal": "firstActivity", "pastPONR": True})
    assert result["statusCode"] == 409


# ==========================================================================
# GET /cancelProductOrder/{id}
# ==========================================================================


def test_get_cancellation_unknown_is_404(as_caller: Any, dsql: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{uuid.uuid4()}"), None
    )
    assert result["statusCode"] == 404


def test_get_cancellation_returns_resource(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    created = _cancel(order_id)
    cancel_id = _body(created)["id"]
    result = router.handler(
        make_api_event(method="GET", path=f"{CANCEL}/{cancel_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["@type"] == "CancelProductOrder"
    assert body["productOrder"]["id"] == order_id
    assert body["cancellationReason"] == "Customer withdrew the request"
