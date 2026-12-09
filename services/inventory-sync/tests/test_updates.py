"""Unit tests for ``updates.py`` (task 4.4): list/get/cancel/retry — the
spec scenarios "Collection retrieval is paginated with totals", "Collection
is filterable by state", "Cancellation before dispatch", "Cancellation of a
dispatched update is reported past the point of no return" and "Operator
retries a failed update" (re-sent with the same key; on confirm the
projection updates and the fallout resolves).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from principals import PM, SUBMITTER_M2M

from inventory_sync import router
from inventory_sync.hub_adapter import ConnectorResult

BASE = "/tmf-api/inventorySyncManagement/v5"
COLLECTION = f"{BASE}/inventoryUpdate"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_update(
    db_conn: Any,
    *,
    key: str = "key-1",
    state: str = "accepted",
    order_item_id: str = "1",
    attempts: int = 0,
) -> str:
    from datetime import UTC, datetime

    update_id = str(uuid.uuid4())
    row: dict[str, Any] = {
        "id": update_id,
        "idempotency_key": key,
        "inventory_type": "product",
        "action": "activate",
        "order_id": "order-1",
        "order_item_id": order_item_id,
        "site_id": "site-a",
        "inventory_item_id": None,
        "payload": {
            "inventoryType": "product",
            "action": "activate",
            "orderId": "order-1",
            "orderItemId": order_item_id,
            "siteId": "site-a",
            "inventory": {
                "@type": "ProductInventoryInput",
                "productSpecification": {"id": "spec-1"},
            },
        },
        "state": state,
        "attempts": attempts,
        "assigned_system_id": "inventory-simulator",
        "external_ref": "inv-1" if state in ("sent", "confirmed") else None,
        "last_error": None,
        "confirmation_id": None,
        "created_at": datetime(2026, 12, 6, 18, 0, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 6, 18, 0, tzinfo=UTC),
        "sent_at": datetime(2026, 12, 6, 18, 0, 1, tzinfo=UTC)
        if state in ("sent", "confirmed")
        else None,
        "confirmed_at": None,
        "cancelled_at": None,
        "confirm_by": datetime(2026, 12, 6, 18, 1, tzinfo=UTC),
    }
    db_conn.seed("inventory_update", [row])
    return update_id


def _seed_projection(db_conn: Any, update_id: str) -> None:
    db_conn.seed(
        "inventory_projection",
        [
            {
                "id": str(uuid.uuid4()),
                "order_id": "order-1",
                "order_item_id": "1",
                "site_id": "site-a",
                "inventory_type": "product",
                "state": "pending",
                "last_confirmed_at": None,
                "in_flight_update_id": update_id,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


# ==========================================================================
# Collection retrieval is paginated with totals / filterable by state
# ==========================================================================


def test_collection_retrieval_is_paginated_with_totals(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(PM)
    for index in range(3):
        _seed_update(db_conn, key=f"key-{index}", order_item_id=str(index))
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="offset=0&limit=2"),
        None,
    )
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "2"
    assert len(_body(result)) == 2


def test_collection_is_filterable_by_state(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(PM)
    _seed_update(db_conn, key="key-1", state="accepted")
    _seed_update(db_conn, key="key-2", state="failed", order_item_id="2")
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="state=failed"),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert result["headers"]["x-total-count"] == "1"
    assert all(item["state"] == "failed" for item in body)


def test_unknown_state_filter_is_400(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="state=nope"),
        None,
    )
    assert result["statusCode"] == 400


def test_unknown_fields_attribute_is_400(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    _seed_update(db_conn)
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="fields=nope"),
        None,
    )
    assert result["statusCode"] == 400


def test_fields_selection_projects(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    _seed_update(db_conn)
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="fields=id,state"),
        None,
    )
    assert result["statusCode"] == 200
    item = _body(result)[0]
    # The required identity fields ride along regardless of the selection.
    assert set(item) == {
        "id",
        "state",
        "href",
        "@type",
        "inventoryType",
        "action",
        "orderId",
        "orderItemId",
        "attempts",
        "assignedSystemId",
        "createdAt",
        "updatedAt",
    }


# ==========================================================================
# Get
# ==========================================================================


def test_get_unknown_is_404(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{uuid.uuid4()}"),
        None,
    )
    assert result["statusCode"] == 404


# ==========================================================================
# Cancellation before dispatch / past PONR
# ==========================================================================


def test_cancellation_before_dispatch(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    update_id = _seed_update(db_conn, state="accepted")
    _seed_projection(db_conn, update_id)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{update_id}/cancel"),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "cancelled"
    assert body["cancelledAt"] is not None
    # No call to the SoT.
    assert seam.invocations == []
    # The projection's in-flight ref is cleared; the confirmed state is
    # unchanged (still pending — no confirmation happened).
    projection = db_conn.tables["inventory_projection"][0]
    assert projection["in_flight_update_id"] is None
    assert projection["state"] == "pending"
    # Exactly one cancelled event.
    states = [
        env["data"]["event"]["inventoryUpdate"]["state"]
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert states == ["cancelled"]


def test_cancellation_of_already_cancelled_is_a_no_op(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    update_id = _seed_update(db_conn, state="cancelled")
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{update_id}/cancel"),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "cancelled"
    assert publisher.published == []


@pytest.mark.parametrize("state", ["sent", "confirmed", "failed"])
def test_cancellation_past_ponr_is_409(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    seeded_assignments: Any,
    state: str,
) -> None:
    as_caller(SUBMITTER_M2M)
    update_id = _seed_update(db_conn, state=state)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{update_id}/cancel"),
        None,
    )
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "PastPointOfNoReturn"
    # The instruction is unchanged.
    assert db_conn.tables["inventory_update"][0]["state"] == state
    assert publisher.published == []


def test_cancel_by_unauthorized_caller_is_403(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    vp.decision = "EXPLICIT_DENY"
    as_caller(PM)
    update_id = _seed_update(db_conn, state="accepted")
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{update_id}/cancel"),
        None,
    )
    assert result["statusCode"] == 403
    assert db_conn.tables["inventory_update"][0]["state"] == "accepted"


# ==========================================================================
# Operator retries a failed update
# ==========================================================================


def test_operator_retries_a_failed_update(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    """Retry re-sends with the SAME key; on confirm the projection updates
    and the fallout resolves."""
    from datetime import UTC, datetime

    as_caller(SUBMITTER_M2M)
    update_id = _seed_update(db_conn, state="failed", attempts=3)
    db_conn.tables["inventory_update"][0]["last_error"] = "rejected by the SoT"
    _seed_projection(db_conn, update_id)
    db_conn.seed(
        "inventory_fallout",
        [
            {
                "id": str(uuid.uuid4()),
                "update_id": update_id,
                "order_id": "order-1",
                "order_item_id": "1",
                "system_id": "inventory-simulator",
                "reason": "rejected by the SoT",
                "state": "open",
                "created_at": datetime(2026, 12, 6, 18, 6, tzinfo=UTC),
                "resolved_at": None,
            }
        ],
    )
    # The retry re-dispatch completes synchronously.
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref="inv-1",
        data={"confirmationId": "conf-1"},
        error=None,
    )
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{update_id}/retry"),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "confirmed"
    # Re-sent with the same idempotency key.
    assert seam.invocations[0]["idempotency_key"] == "key-1"
    # The projection updated.
    projection = db_conn.tables["inventory_projection"][0]
    assert projection["state"] == "active"
    assert projection["last_confirmed_at"] is not None
    assert projection["in_flight_update_id"] is None
    # The fallout resolved.
    fallout = db_conn.tables["inventory_fallout"][0]
    assert fallout["state"] == "resolved"
    assert fallout["resolved_at"] is not None
    # Events: sent (retry) + confirmed + the type event.
    states = [
        env["data"]["event"]["inventoryUpdate"]["state"]
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert states == ["sent", "confirmed"]
    # REV-IS-2: the retry's sent event reflects the COMMITTED row — the
    # attempts reset to 0 (the in-hand dict carried the pre-reset count 3).
    sent_event = next(
        env
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
        and env["data"]["event"]["inventoryUpdate"]["state"] == "sent"
    )
    assert sent_event["data"]["event"]["inventoryUpdate"]["attempts"] == 0
    # REV-IS-3: the retry re-dispatch completed inline — the SoT reference
    # is stamped on the instruction (the failed row's external_ref was NULL)
    # and the type event carries the SoT item id, not the projection id.
    assert db_conn.tables["inventory_update"][0]["external_ref"] == "inv-1"
    product_event = next(
        env
        for env in publisher.published
        if env["type"].endswith("ProductStateChangeEvent")
    )
    assert product_event["data"]["event"]["product"]["id"] == "inv-1"
    assert any(
        env["type"] == "galaxy.inventory-sync.ProductStateChangeEvent"
        for env in publisher.published
    )


@pytest.mark.parametrize("state", ["accepted", "sent", "confirmed", "cancelled"])
def test_retry_of_non_failed_is_409(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    seeded_assignments: Any,
    state: str,
) -> None:
    as_caller(SUBMITTER_M2M)
    update_id = _seed_update(db_conn, state=state)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{update_id}/retry"),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert db_conn.tables["inventory_update"][0]["state"] == state


def test_retry_by_unauthorized_caller_is_403(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    vp.decision = "EXPLICIT_DENY"
    as_caller(PM)
    update_id = _seed_update(db_conn, state="failed")
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{update_id}/retry"),
        None,
    )
    assert result["statusCode"] == 403
    assert db_conn.tables["inventory_update"][0]["state"] == "failed"
