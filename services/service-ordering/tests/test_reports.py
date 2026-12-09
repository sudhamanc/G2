"""Unit tests for the status-report, hold and unhold handlers (task 4.5).

Driven through the router with the in-memory DSQL + moto idempotency — no
AWS. Covers the spec scenarios: first fulfillment activity advances the order,
a held order is frozen until resumed, a redelivered report changes nothing,
the held-report 409, the unknown-order 404 and the unknown-item 400.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from galaxy_common.testing import make_api_event
from principals import ORDER_OPERATIONS

from service_ordering import router

BASE = "/tmf-api/serviceOrderingManagement/v5"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_order(dsql: Any, *, state: str = "acknowledged") -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "service_order",
        [
            {
                "id": order_id,
                "product_order_id": PO_ID,
                "state": state,
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return order_id


def _seed_item(dsql: Any, order_id: str, *, past_ponr: bool = False) -> str:
    item_id = str(uuid.uuid4())
    dsql.seed(
        "service_order_item",
        [
            {
                "id": item_id,
                "service_order_id": order_id,
                "action": "add",
                "state": "acknowledged",
                "product_order_item_id": "1",
                "service_specification_id": "ss-1",
                "service_role": "CFS",
                "site_id": "site-a",
                "rule_version_id": "rv-1",
                "rule_version_number": 1,
                "last_applied_revision_id": None,
                "past_ponr": past_ponr,
                "ponr_details": None,
                "characteristics": {},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return item_id


def _report(
    order_id: str, payload: dict[str, Any], *, key: str = "k1"
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/serviceOrder/{order_id}/fulfillmentStatusReport",
            body=payload,
            headers={"Idempotency-Key": key},
        ),
        None,
    )


def _action(order_id: str, action: str, *, key: str | None = None) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key else {}
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/serviceOrder/{order_id}/{action}",
            headers=headers,
        ),
        None,
    )


# ==========================================================================
# First fulfillment activity advances the service order
# ==========================================================================


def test_first_fulfillment_activity_advances_the_service_order(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = _report(order_id, {"signal": "firstActivity"})
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    # Exactly one state-change event, subject = the service order id.
    assert len(publisher.published) == 1
    env = publisher.published[0]
    assert env["type"] == "galaxy.service-ordering.ServiceOrderStateChangeEvent"
    assert env["subject"] == order_id
    assert env["orderid"] == PO_ID
    assert env["data"]["event"]["serviceOrder"]["state"] == "inProgress"


def test_work_complete_advances_to_completed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _report(order_id, {"signal": "workComplete"})
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "completed"


# ==========================================================================
# A held service order is frozen until resumed
# ==========================================================================


def test_held_service_order_is_frozen_until_resumed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    # Hold → held + one state-change event.
    hold = _action(order_id, "hold")
    assert hold["statusCode"] == 200
    assert _body(hold)["state"] == "held"
    assert len(publisher.published) == 1
    # A fulfillment report while held → 409, state remains held.
    report = _report(order_id, {"signal": "workComplete"})
    assert report["statusCode"] == 409
    assert _body(report)["reason"] == "StateConflict"
    # Unhold → inProgress again.
    unhold = _action(order_id, "unhold")
    assert unhold["statusCode"] == 200
    assert _body(unhold)["state"] == "inProgress"


def test_hold_from_a_non_in_progress_state_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = _action(order_id, "hold")
    assert result["statusCode"] == 409


def test_unhold_from_a_non_held_state_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _action(order_id, "unhold")
    assert result["statusCode"] == 409


# ==========================================================================
# A redelivered fulfillment report changes nothing
# ==========================================================================


def test_redelivered_fulfillment_report_changes_nothing(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    first = _report(order_id, {"signal": "firstActivity"}, key="same-key")
    assert first["statusCode"] == 200
    assert len(publisher.published) == 1
    # Redelivery with the same key → the original result, no second event.
    second = _report(order_id, {"signal": "firstActivity"}, key="same-key")
    assert second["statusCode"] == 200
    assert _body(second)["state"] == "inProgress"
    assert len(publisher.published) == 1  # no second event


# ==========================================================================
# PONR facts (per item, orthogonal, monotonic)
# ==========================================================================


def test_ponr_fact_is_stored_on_the_item(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    item_id = _seed_item(dsql, order_id)
    result = _report(
        order_id,
        {
            "signal": "firstActivity",
            "items": [
                {
                    "itemId": item_id,
                    "pastPONR": True,
                    "reportedBy": "cosmos",
                    "details": "crew dispatched",
                }
            ],
        },
    )
    assert result["statusCode"] == 200
    # The fact is stored on the item (retrievable on the read).
    item = dsql.tables["service_order_item"][0]
    assert item["past_ponr"] is True
    assert item["ponr_details"]["reportedBy"] == "cosmos"
    # A fact never moves a state to cancelled by itself — the signal moved it.
    assert _body(result)["state"] == "inProgress"


def test_unknown_ponr_item_id_is_400(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)
    result = _report(
        order_id,
        {
            "signal": "firstActivity",
            "items": [{"itemId": "not-an-item", "pastPONR": True}],
        },
    )
    assert result["statusCode"] == 400
    assert "not-an-item" in _body(result)["message"]


# ==========================================================================
# Unknown order / cancellation confirmation
# ==========================================================================


def test_report_for_an_unknown_order_is_404(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _report(str(uuid.uuid4()), {"signal": "firstActivity"})
    assert result["statusCode"] == 404


def test_cancellation_confirmed_moves_the_record_to_done(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="pendingCancellation")
    cancellation_id = str(uuid.uuid4())
    dsql.seed(
        "service_order_cancellation",
        [
            {
                "id": cancellation_id,
                "service_order_id": order_id,
                "state": "inProgress",
                "cancellation_reason": None,
                "requested_cancellation_date": None,
                "effective_cancellation_date": None,
                "completion_message": None,
                "ponr_report": None,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    result = _report(order_id, {"signal": "cancellationConfirmed"})
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "cancelled"
    # The cancellation record moved to done.
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "done"
    assert record["effective_cancellation_date"] is not None
    # Two events: the cancellation state change + the service-order state change.
    types = [env["type"] for env in publisher.published]
    assert "galaxy.service-ordering.CancelServiceOrderStateChangeEvent" in types
    assert "galaxy.service-ordering.ServiceOrderStateChangeEvent" in types


def test_report_without_authorization_is_403(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    from principals import PM

    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    order_id = _seed_order(dsql)
    result = _report(order_id, {"signal": "firstActivity"})
    assert result["statusCode"] == 403


def test_report_without_idempotency_key_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/serviceOrder/{order_id}/fulfillmentStatusReport",
            body={"signal": "firstActivity"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"
