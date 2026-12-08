"""Unit tests for the projection + fallout reads (task 4.5) — "Billing state
visible after confirmation" (``active`` + confirmation timestamp), "Collection
retrieval reports totals" (≤10 entries, consistent totals headers),
"Unauthenticated read is rejected" (401 TMF shape), fallout filters and the
fallout item naming the order item, instruction and reason."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from galaxy_common.testing import make_api_event
from principals import SUBMITTER_M2M

from billing_bridge import router

BASE = "/tmf-api/billingBridgeManagement/v5"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_state(
    db_conn: Any, *, order_item_id: str, state: str, account: str = "ba-77"
) -> str:
    entry_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_state",
        [
            {
                "id": entry_id,
                "order_id": "po-77",
                "order_item_id": order_item_id,
                "billing_account_id": account,
                "state": state,
                "last_transition_at": now.isoformat(),
                "external_charge_ref": "ch-x"
                if state in ("active", "stopped")
                else None,
                "in_flight_instruction_id": None,
                "in_flight_instruction_kind": None,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ],
    )
    return entry_id


# ==========================================================================
# Billing state visible after confirmation
# ==========================================================================


def test_billing_state_visible_after_confirmation(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    entry_id = _seed_state(db_conn, order_item_id="oi-9", state="active")
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/billingState/{entry_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["@type"] == "BillingState"
    assert body["state"] == "active"
    assert body["lastTransitionAt"]  # the confirmation timestamp
    assert body["externalChargeRef"] == "ch-x"


def test_billing_state_collection_filters_and_totals(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    for index in range(12):
        _seed_state(db_conn, order_item_id=f"oi-{index}", state="active")
    _seed_state(db_conn, order_item_id="oi-x", state="not-billable", account="ba-88")
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/billingState",
            query_string="offset=0&limit=10",
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert len(_body(result)) == 10
    assert result["headers"]["x-total-count"] == "13"
    assert result["headers"]["x-result-count"] == "10"
    # Filter by state.
    as_caller(SUBMITTER_M2M)
    filtered = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/billingState",
            query_string="state=not-billable",
        ),
        None,
    )
    assert len(_body(filtered)) == 1
    assert _body(filtered)[0]["billingAccountId"] == "ba-88"


def test_billing_state_empty_id_filter_is_400(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    """BB-02: a present-but-empty id filter (contract ``minLength: 1``) is a
    400 naming the parameter — not a silent 200 empty page."""
    _seed_state(db_conn, order_item_id="oi-9", state="active")
    as_caller(SUBMITTER_M2M)
    for query in ("billingAccountId=", "orderId=", "orderItemId="):
        result = router.handler(
            make_api_event(
                method="GET", path=f"{BASE}/billingState", query_string=query
            ),
            None,
        )
        assert result["statusCode"] == 400, query
        assert _body(result)["reason"] == "InvalidInput", query


def test_in_flight_instruction_is_surfaced(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    """A charge-stop in flight keeps the state ``active`` and is visible as
    ``inFlightInstruction`` (the spec's scenario)."""
    entry_id = _seed_state(db_conn, order_item_id="oi-9", state="active")
    instruction_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_instruction",
        [
            {
                "id": instruction_id,
                "idempotency_key": "key-stop",
                "kind": "charge-stop",
                "state": "sent",
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "product_specification_id": None,
                "billing_account_id": "ba-77",
                "charge_start_date": None,
                "system_id": "nrm-simulator",
                "external_charge_ref": "ch-x",
                "attempts": 1,
                "last_error": None,
                "confirmation_id": None,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "sent_at": now.isoformat(),
                "confirmed_at": None,
                "cancelled_at": None,
                "confirm_by": None,
            }
        ],
    )
    db_conn.tables["billing_state"][0]["in_flight_instruction_id"] = instruction_id
    db_conn.tables["billing_state"][0]["in_flight_instruction_kind"] = "charge-stop"
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/billingState/{entry_id}"), None
    )
    body = _body(result)
    assert body["state"] == "active"
    assert body["inFlightInstruction"] == {
        "id": instruction_id,
        "kind": "charge-stop",
        "state": "sent",
    }


# ==========================================================================
# Unauthenticated read is rejected
# ==========================================================================


def test_unauthenticated_billing_state_read_is_401(db_conn: Any, provider: Any) -> None:
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/billingState"), None
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"
    assert body["reason"]


# ==========================================================================
# Fallout reads
# ==========================================================================


def test_fallout_item_names_order_item_instruction_and_reason(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    fallout_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_fallout",
        [
            {
                "id": fallout_id,
                "instruction_id": "instr-1",
                "order_id": "po-77",
                "order_item_id": "oi-10",
                "system_id": "nrm-simulator",
                "reason": "target-4xx: charge start rejected",
                "state": "open",
                "created_at": now.isoformat(),
                "resolved_at": None,
            }
        ],
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/billingFallout/{fallout_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["@type"] == "BillingFallout"
    assert body["orderItemId"] == "oi-10"
    assert body["instructionId"] == "instr-1"
    assert "charge start rejected" in body["reason"]
    assert body["state"] == "open"


def test_fallout_collection_filters(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    now = datetime.now(UTC)
    for index in range(3):
        db_conn.seed(
            "billing_fallout",
            [
                {
                    "id": str(uuid.uuid4()),
                    "instruction_id": f"instr-{index}",
                    "order_id": "po-77",
                    "order_item_id": f"oi-{index}",
                    "system_id": "nrm-simulator",
                    "reason": "rejected",
                    "state": "open" if index < 2 else "resolved",
                    "created_at": now.isoformat(),
                    "resolved_at": None if index < 2 else now.isoformat(),
                }
            ],
        )
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/billingFallout", query_string="state=open"
        ),
        None,
    )
    assert len(_body(result)) == 2
    assert result["headers"]["x-total-count"] == "2"
    as_caller(SUBMITTER_M2M)
    by_instruction = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/billingFallout",
            query_string="instructionId=instr-1",
        ),
        None,
    )
    assert len(_body(by_instruction)) == 1
    assert _body(by_instruction)[0]["instructionId"] == "instr-1"


def test_fallout_empty_id_filter_is_400(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    """BB-02: a present-but-empty id filter (contract ``minLength: 1``) is a
    400 naming the parameter — not a silent 200 empty page."""
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_fallout",
        [
            {
                "id": str(uuid.uuid4()),
                "instruction_id": "instr-1",
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "system_id": "nrm-simulator",
                "reason": "rejected",
                "state": "open",
                "created_at": now.isoformat(),
                "resolved_at": None,
            }
        ],
    )
    as_caller(SUBMITTER_M2M)
    for query in ("instructionId=", "orderId=", "orderItemId="):
        result = router.handler(
            make_api_event(
                method="GET", path=f"{BASE}/billingFallout", query_string=query
            ),
            None,
        )
        assert result["statusCode"] == 400, query
        assert _body(result)["reason"] == "InvalidInput", query


def test_unknown_fallout_is_404(as_caller: Any, db_conn: Any, provider: Any) -> None:
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/billingFallout/{uuid.uuid4()}"), None
    )
    assert result["statusCode"] == 404
