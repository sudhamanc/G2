"""Unit tests for the status-report, hold and unhold handlers (task 4.5).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: first activity advances to inProgress, unknown order 404,
redelivered report changes nothing (idempotency replay), and a held order is
frozen until resumed.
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


def _report(
    order_id: str,
    payload: dict[str, Any],
    *,
    key: str = "key-r",
    correlation: str | None = None,
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key}
    if correlation:
        headers["X-Correlation-Id"] = correlation
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
            headers=headers,
            body=payload,
        ),
        None,
    )


def _action(order_id: str, action: str, *, key: str | None = None) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key else {}
    return router.handler(
        make_api_event(
            method="POST", path=f"{COLLECTION}/{order_id}/{action}", headers=headers
        ),
        None,
    )


# ==========================================================================
# Status reports
# ==========================================================================


def test_first_activity_advances_to_in_progress(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = _report(order_id, {"signal": "firstActivity"}, correlation="corr-1")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    # Exactly one state-change event, order-scoped, with the request's
    # correlation id.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderStateChangeEvent"
    assert envelope["subject"] == order_id
    assert envelope["orderid"] == order_id
    assert envelope["correlationid"] == "corr-1"
    assert envelope["data"]["event"]["productOrder"] == {
        "id": order_id,
        "state": "inProgress",
    }


def test_report_for_unknown_order_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _report(str(uuid.uuid4()), {"signal": "firstActivity"})
    assert result["statusCode"] == 404


def test_report_from_final_state_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="completed")
    result = _report(order_id, {"signal": "firstActivity"})
    assert result["statusCode"] == 409
    assert dsql.tables["product_order"][0]["state"] == "completed"
    assert publisher.published == []


def test_unknown_signal_is_400(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = _report(order_id, {"signal": "teleport"})
    assert result["statusCode"] == 400


def test_report_missing_idempotency_key_is_400(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    event = make_api_event(
        method="POST",
        path=f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
        body={"signal": "firstActivity"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


def test_redelivered_report_changes_nothing(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    """The same report (same Idempotency-Key) replays the original result —
    no second state change, no second event."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    first = _report(order_id, {"signal": "firstActivity"}, key="key-r")
    assert first["statusCode"] == 200
    assert len(publisher.published) == 1
    second = _report(order_id, {"signal": "firstActivity"}, key="key-r")
    assert second["statusCode"] == 200
    assert _body(second)["id"] == _body(first)["id"]
    # Still exactly one event; the state is unchanged.
    assert len(publisher.published) == 1
    assert dsql.tables["product_order"][0]["state"] == "inProgress"


# ==========================================================================
# Hold / unhold — a held order is frozen until resumed
# ==========================================================================


def test_held_order_is_frozen_until_resumed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    # Hold.
    result = _action(order_id, "hold")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "held"
    assert len(publisher.published) == 1
    publisher.published.clear()
    # A state-changing report while held is a 409; the state remains held.
    report = _report(order_id, {"signal": "workComplete"})
    assert report["statusCode"] == 409
    assert "held" in _body(report)["message"]
    assert dsql.tables["product_order"][0]["state"] == "held"
    assert publisher.published == []
    # A patch while held is a 409 (the patch state guard).
    # (hold from a non-inProgress state is a 409)
    again = _action(order_id, "hold")
    assert again["statusCode"] == 409
    # Release the hold.
    result = _action(order_id, "unhold")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    assert len(publisher.published) == 1


def test_hold_from_wrong_state_is_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = _action(order_id, "hold")
    assert result["statusCode"] == 409
    assert dsql.tables["product_order"][0]["state"] == "acknowledged"


def test_unhold_from_wrong_state_is_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _action(order_id, "unhold")
    assert result["statusCode"] == 409


def test_hold_unknown_order_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _action(str(uuid.uuid4()), "hold")
    assert result["statusCode"] == 404
