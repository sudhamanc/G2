"""Unit tests for the cancellation handlers + propagation (task 4.5).

Driven through the router (direct command) and ``propagate_cancellation``
(the event path) with the in-memory DSQL + moto idempotency — no AWS. Covers
the spec scenarios: cancellation propagates before PONR, cancellation of a
service order with no fulfillment work completes immediately, work past PONR
is reported not silently cancelled, and the final-state / active-cancellation
409s.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from principals import ORDER_OPERATIONS

from service_ordering import cancellation, repository, router

BASE = "/tmf-api/serviceOrderingManagement/v5"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"
CORR = "corr-cancel-1"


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
                "ponr_details": (
                    {
                        "reportedBy": "cosmos",
                        "details": "crew dispatched",
                        "reportedAt": "2026-12-06T18:00:00+00:00",
                    }
                    if past_ponr
                    else None
                ),
                "characteristics": {},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return item_id


def _cancel(order_id: str, *, key: str = "k1") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/cancelServiceOrder",
            body={"serviceOrder": {"id": order_id}, "cancellationReason": "withdrawn"},
            headers={"Idempotency-Key": key},
        ),
        None,
    )


def _get_cancellation(cancellation_id: str) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/cancelServiceOrder/{cancellation_id}"
        ),
        None,
    )


# ==========================================================================
# Cancellation propagates before PONR (the event path, §3.5)
# ==========================================================================


def test_cancellation_propagates_before_ponr(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: an in-flight service order (all items before PONR)
    moves to pendingCancellation with a CancelServiceOrderCreateEvent and a
    CancelServiceOrderStateChangeEvent published for the transition."""
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    # The service order moved to pendingCancellation.
    assert dsql.tables["service_order"][0]["state"] == "pendingCancellation"
    types = [env["type"] for env in publisher.published]
    assert "galaxy.service-ordering.CancelServiceOrderCreateEvent" in types
    assert "galaxy.service-ordering.CancelServiceOrderStateChangeEvent" in types
    assert "galaxy.service-ordering.ServiceOrderStateChangeEvent" in types
    # The cancellation record is inProgress (the order is in a cancellation
    # state).
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "inProgress"
    assert record["service_order_id"] == order_id


def test_cancellation_of_no_fulfillment_work_completes_immediately(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: an acknowledged service order with no fulfillment
    activity reaches cancelled immediately, with the cancellation events
    published (three outbox rows in one transaction)."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    assert dsql.tables["service_order"][0]["state"] == "cancelled"
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "done"
    assert record["effective_cancellation_date"] is not None
    types = [env["type"] for env in publisher.published]
    assert types.count("galaxy.service-ordering.CancelServiceOrderCreateEvent") == 1
    assert (
        types.count("galaxy.service-ordering.CancelServiceOrderStateChangeEvent") == 1
    )
    assert types.count("galaxy.service-ordering.ServiceOrderStateChangeEvent") == 1


def test_propagation_is_naturally_idempotent(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """A redelivered event finds terminal states and transitions nothing."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    assert len(publisher.published) == 3
    # Redelivery: the order is cancelled (final) → skipped, no new events.
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    assert len(publisher.published) == 3


# ==========================================================================
# CR-SO-01 — the apply transaction re-loads the order: a concurrent state
# change is never overwritten with a stale-state transition (design §2 OCC
# table, T-16)
# ==========================================================================


def test_propagation_does_not_overwrite_a_concurrent_state_change(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent transaction advances the order acknowledged → inProgress
    between the propagation's load and its apply transaction. The apply
    re-loads the order inside its own transaction and plans from the FRESH
    state: pendingCancellation (the inProgress mapping), never the stale
    acknowledged → cancelled immediate-cancel that would bypass
    pendingCancellation with a disallowed transition."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)

    original_load = repository.load_service_orders_by_product_order

    def racing_load(conn: Any, product_order_id: str) -> list[dict[str, Any]]:
        orders = original_load(conn, product_order_id)
        # The concurrent state change commits after the load transaction.
        dsql.tables["service_order"][0]["state"] = "inProgress"
        return orders

    monkeypatch.setattr(repository, "load_service_orders_by_product_order", racing_load)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)

    # The fresh state drove the plan — not the stale one.
    assert dsql.tables["service_order"][0]["state"] == "pendingCancellation"
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "inProgress"  # the cancellation-state mapping
    types = [env["type"] for env in publisher.published]
    assert types.count("galaxy.service-ordering.ServiceOrderStateChangeEvent") == 1


def test_propagation_noops_when_a_concurrent_change_reaches_a_final_state(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent transaction completes the order between the load and the
    apply: the apply re-loads, finds a final state and skips — no overwrite,
    no events."""
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)

    original_load = repository.load_service_orders_by_product_order

    def racing_load(conn: Any, product_order_id: str) -> list[dict[str, Any]]:
        orders = original_load(conn, product_order_id)
        dsql.tables["service_order"][0]["state"] = "completed"
        return orders

    monkeypatch.setattr(repository, "load_service_orders_by_product_order", racing_load)
    published = cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)

    assert dsql.tables["service_order"][0]["state"] == "completed"
    assert published == []
    assert publisher.published == []
    assert "service_order_cancellation" not in dsql.tables


def test_propagation_noops_on_a_lost_race_conflict(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defense in depth: if the state still changes between the in-transaction
    reload and the conditional UPDATE (zero rows), the apply rolls back — no
    cancellation record, no events, the stored state untouched."""
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)

    stale = {
        "id": order_id,
        "state": "acknowledged",  # stale: the stored row is inProgress
        "product_order_id": PO_ID,
    }
    monkeypatch.setattr(
        repository,
        "load_service_order",
        lambda conn, _order_id: dict(stale),
    )
    published = cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)

    # The conditional UPDATE matched zero rows → conflict → rollback.
    assert dsql.tables["service_order"][0]["state"] == "inProgress"
    assert published == []
    assert publisher.published == []
    assert "service_order_cancellation" not in dsql.tables


# ==========================================================================
# Work past PONR is reported, not silently cancelled
# ==========================================================================


def test_work_past_ponr_is_reported_not_silently_cancelled(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: a service order item past PONR is NOT silently
    cancelled — the situation is durably reported (the record carries the
    ponr_report), the state is unchanged and no events are published."""
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id, past_ponr=True)
    cancellation.propagate_cancellation(PO_ID, correlation_id=CORR)
    # The state is unchanged.
    assert dsql.tables["service_order"][0]["state"] == "inProgress"
    # No events (a blocked cancellation is reported, not accepted).
    assert publisher.published == []
    # The record carries the ponr_report.
    record = dsql.tables["service_order_cancellation"][0]
    assert record["state"] == "accepted"
    assert record["ponr_report"]["pastPONR"] is True
    assert record["ponr_report"]["items"][0]["serviceOrderItemId"]


# ==========================================================================
# Direct command (POST /cancelServiceOrder)
# ==========================================================================


def test_direct_cancel_of_acknowledged_order_completes_immediately(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    _seed_item(dsql, order_id)
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    assert (
        result["headers"]["location"]
        == f"{BASE}/cancelServiceOrder/{_body(result)['id']}"
    )
    assert result["headers"]["x-serviceorderstate"] == "cancelled"
    assert dsql.tables["service_order"][0]["state"] == "cancelled"


def test_direct_cancel_of_in_progress_order_moves_to_pending(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)
    result = _cancel(order_id)
    assert result["statusCode"] == 201
    assert result["headers"]["x-serviceorderstate"] == "pendingCancellation"
    assert dsql.tables["service_order"][0]["state"] == "pendingCancellation"


@pytest.mark.parametrize(
    "state", ["completed", "failed", "partial", "cancelled", "rejected"]
)
def test_direct_cancel_of_a_final_state_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any, state: str
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state=state)
    _seed_item(dsql, order_id)
    result = _cancel(order_id)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"


def test_direct_cancel_with_an_active_cancellation_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id)
    dsql.seed(
        "service_order_cancellation",
        [
            {
                "id": str(uuid.uuid4()),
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
    result = _cancel(order_id)
    assert result["statusCode"] == 409


def test_direct_cancel_blocked_by_ponr_reports_not_cancels(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    """Any item past PONR → blocked: record + ponr_report, no state change,
    no events; the report is retrievable via GET."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    _seed_item(dsql, order_id, past_ponr=True)
    result = _cancel(order_id)
    assert result["statusCode"] == 201  # the record is created (a report)
    assert dsql.tables["service_order"][0]["state"] == "inProgress"  # unchanged
    assert publisher.published == []  # no events
    body = _body(result)
    assert body["pastPonrReport"]["pastPONR"] is True
    # The report is retrievable via GET /cancelServiceOrder/{id}.
    fetched = _get_cancellation(body["id"])
    assert fetched["statusCode"] == 200
    assert _body(fetched)["pastPonrReport"]["pastPONR"] is True


def test_direct_cancel_unknown_order_is_404(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _cancel(str(uuid.uuid4()))
    assert result["statusCode"] == 404


def test_direct_cancel_without_authorization_is_403(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    from principals import PM

    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    order_id = _seed_order(dsql)
    result = _cancel(order_id)
    assert result["statusCode"] == 403


def test_get_cancel_service_order_unknown_is_404(as_caller: Any, dsql: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _get_cancellation(str(uuid.uuid4()))
    assert result["statusCode"] == 404
