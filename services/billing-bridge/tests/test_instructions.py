"""Unit tests for list/get/cancel/retry (task 4.4) — the spec scenarios:

- "Collection is filterable by state and kind";
- "Cancellation before dispatch" (cancelled, no call, billing state unchanged);
- "Cancellation of a dispatched instruction is reported past the point of no
  return" (409, unchanged);
- "Operator retries a failed instruction" (same key; on confirm the billing
  state becomes ``active`` and the fallout resolves);
- "Retry by an unauthorized caller is forbidden" (403, unchanged) and the
  system-principal retry → 403;
- BB-DEV-4: an ``admin`` user and the canonical camel ``orderOperations``
  group pass the retry's operator gate.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from principals import (
    ADMIN,
    ORDER_OPERATIONS,
    ORDER_OPERATIONS_CAMEL,
    PM,
    SUBMITTER_M2M,
)

from billing_bridge import router
from billing_bridge.hub_adapter import ConnectorResult

BASE = "/tmf-api/billingBridgeManagement/v5"
COLLECTION = f"{BASE}/billingInstruction"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_instruction(
    db_conn: Any,
    *,
    key: str,
    state: str = "accepted",
    kind: str = "charge-start",
    order_item_id: str = "oi-9",
    attempts: int = 0,
) -> str:
    """Seed one instruction row directly (bypassing the accept flow)."""
    instruction_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_instruction",
        [
            {
                "id": instruction_id,
                "idempotency_key": key,
                "kind": kind,
                "state": state,
                "order_id": "po-77",
                "order_item_id": order_item_id,
                "product_specification_id": "spec-billable",
                "billing_account_id": "ba-77",
                "charge_start_date": "2026-12-01",
                "system_id": "nrm-simulator",
                "external_charge_ref": None,
                "attempts": attempts,
                "last_error": None,
                "confirmation_id": None,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "sent_at": None,
                "confirmed_at": None,
                "cancelled_at": None,
                "confirm_by": (now + timedelta(minutes=5)).isoformat(),
            }
        ],
    )
    return instruction_id


# ==========================================================================
# Collection is filterable by state and kind
# ==========================================================================


def test_collection_filterable_by_state_and_kind(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    _seed_instruction(db_conn, key="key-failed", state="failed", order_item_id="oi-10")
    _seed_instruction(db_conn, key="key-confirmed", state="confirmed")
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="GET", path=COLLECTION, query_string="state=failed&kind=charge-start"
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["state"] == "failed"
    assert body[0]["kind"] == "charge-start"
    assert result["headers"]["x-total-count"] == "1"
    assert result["headers"]["x-result-count"] == "1"


def test_collection_empty_id_filter_is_400(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    """BB-02: a present-but-empty id filter (contract ``minLength: 1``) is a
    400 naming the parameter — not a silent 200 empty page from a bound
    parameter that matches nothing."""
    _seed_instruction(db_conn, key="key-1")
    as_caller(SUBMITTER_M2M)
    for query in ("billingAccountId=", "orderId=", "orderItemId="):
        result = router.handler(
            make_api_event(method="GET", path=COLLECTION, query_string=query),
            None,
        )
        assert result["statusCode"] == 400, query
        assert _body(result)["reason"] == "InvalidInput", query


def test_collection_paging_and_totals_headers(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    for index in range(12):
        _seed_instruction(db_conn, key=f"key-{index}", order_item_id=f"oi-{index}")
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="offset=0&limit=10"),
        None,
    )
    assert result["statusCode"] == 200
    assert len(_body(result)) == 10
    assert result["headers"]["x-total-count"] == "12"
    assert result["headers"]["x-result-count"] == "10"


def test_unknown_fields_attribute_is_400(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="fields=bogus"),
        None,
    )
    assert result["statusCode"] == 400
    assert "bogus" in _body(result)["message"]


def test_get_unknown_instruction_is_404(
    as_caller: Any, db_conn: Any, provider: Any
) -> None:
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{uuid.uuid4()}"), None
    )
    assert result["statusCode"] == 404


# ==========================================================================
# Cancellation before dispatch
# ==========================================================================


def test_cancellation_before_dispatch(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, publisher: Any, seam: Any
) -> None:
    instruction_id = _seed_instruction(db_conn, key="key-1")
    # Seed the billing state (pending, in-flight).
    db_conn.seed(
        "billing_state",
        [
            {
                "id": str(uuid.uuid4()),
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "billing_account_id": "ba-77",
                "state": "pending",
                "last_transition_at": datetime.now(UTC).isoformat(),
                "external_charge_ref": None,
                "in_flight_instruction_id": instruction_id,
                "in_flight_instruction_kind": "charge-start",
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
        ],
    )
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/cancel"),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "cancelled"
    assert body["cancelledAt"]
    # No call to the billing system.
    assert seam.invocations == []
    # The billing state is UNCHANGED (pending) with the in-flight cleared.
    state_row = db_conn.tables["billing_state"][0]
    assert state_row["state"] == "pending"
    assert state_row["in_flight_instruction_id"] is None
    # The cancelled transition published an event.
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["data"]["event"]["billingInstruction"]["state"]
        == "cancelled"
    )


@pytest.mark.parametrize("state", ["sent", "confirmed", "failed"])
def test_cancellation_after_ponr_is_409(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, publisher: Any, state: str
) -> None:
    instruction_id = _seed_instruction(db_conn, key="key-1", state=state)
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/cancel"),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "PastPointOfNoReturn"
    # The instruction is unchanged.
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == state
    assert publisher.published == []


# ==========================================================================
# Operator retries a failed instruction
# ==========================================================================


def test_operator_retry_re_sends_with_the_same_key(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
) -> None:
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-retry", data=None, error=None
    )
    instruction_id = _seed_instruction(
        db_conn, key="key-failed", state="failed", attempts=5
    )
    # Seed the open fallout item.
    fallout_id = str(uuid.uuid4())
    db_conn.seed(
        "billing_fallout",
        [
            {
                "id": fallout_id,
                "instruction_id": instruction_id,
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "system_id": "nrm-simulator",
                "reason": "target-4xx: rejected",
                "state": "open",
                "created_at": datetime.now(UTC).isoformat(),
                "resolved_at": None,
            }
        ],
    )
    # Seed the billing state (failed).
    db_conn.seed(
        "billing_state",
        [
            {
                "id": str(uuid.uuid4()),
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "billing_account_id": "ba-77",
                "state": "failed",
                "last_transition_at": datetime.now(UTC).isoformat(),
                "external_charge_ref": None,
                "in_flight_instruction_id": None,
                "in_flight_instruction_kind": None,
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
        ],
    )
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/retry"),
        None,
    )
    assert result["statusCode"] == 200
    # The re-dispatch carried the SAME idempotency key.
    assert seam.invocations[0]["idempotency_key"] == "key-failed"
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "sent"  # re-dispatched (accepted result)
    assert row["external_charge_ref"] == "ch-retry"


def test_operator_retry_confirmation_resolves_fallout_and_activates(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
) -> None:
    """On confirmation the billing state becomes ``active`` and the fallout
    item resolves (the spec's scenario)."""
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref="ch-retry",
        data={"chargeId": "ch-retry", "status": "active"},
        error=None,
    )
    instruction_id = _seed_instruction(
        db_conn, key="key-failed", state="failed", attempts=5
    )
    fallout_id = str(uuid.uuid4())
    db_conn.seed(
        "billing_fallout",
        [
            {
                "id": fallout_id,
                "instruction_id": instruction_id,
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "system_id": "nrm-simulator",
                "reason": "target-4xx: rejected",
                "state": "open",
                "created_at": datetime.now(UTC).isoformat(),
                "resolved_at": None,
            }
        ],
    )
    db_conn.seed(
        "billing_state",
        [
            {
                "id": str(uuid.uuid4()),
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "billing_account_id": "ba-77",
                "state": "failed",
                "last_transition_at": datetime.now(UTC).isoformat(),
                "external_charge_ref": None,
                "in_flight_instruction_id": None,
                "in_flight_instruction_kind": None,
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
        ],
    )
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/retry"),
        None,
    )
    assert result["statusCode"] == 200
    # The billing state became active with the confirmation timestamp.
    state_row = db_conn.tables["billing_state"][0]
    assert state_row["state"] == "active"
    assert state_row["external_charge_ref"] == "ch-retry"
    # The fallout item resolved.
    fallout_row = db_conn.tables["billing_fallout"][0]
    assert fallout_row["state"] == "resolved"
    assert fallout_row["resolved_at"] is not None


def test_retry_of_non_failed_is_409(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any
) -> None:
    instruction_id = _seed_instruction(db_conn, key="key-1", state="accepted")
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/retry"),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"


def test_retry_by_admin_user_passes_operator_gate(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
) -> None:
    """BB-DEV-4: an ``admin`` user passes the retry's operator gate — admin
    is a human operator, consistent with the ``adminFullAccess`` blanket
    permit (design D10's intent is human-vs-machine, not a single named
    group). The retry proceeds (same idempotency key, 200)."""
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-retry-admin", data=None, error=None
    )
    instruction_id = _seed_instruction(
        db_conn, key="key-failed", state="failed", attempts=5
    )
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/retry"),
        None,
    )
    assert result["statusCode"] == 200
    assert seam.invocations[0]["idempotency_key"] == "key-failed"
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "sent"


def test_retry_by_camel_order_operations_group_passes_gate(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
) -> None:
    """BB-DEV-4: the canonical camel ``orderOperations`` Cognito group
    (infra/lib/identity-stack.ts) passes the retry's operator gate — the
    kebab-only check never matched the camel claim."""
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-retry-camel", data=None, error=None
    )
    instruction_id = _seed_instruction(
        db_conn, key="key-failed", state="failed", attempts=5
    )
    as_caller(ORDER_OPERATIONS_CAMEL)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/retry"),
        None,
    )
    assert result["statusCode"] == 200
    assert seam.invocations[0]["idempotency_key"] == "key-failed"
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "sent"


def test_retry_by_unauthorized_caller_is_403(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seam: Any
) -> None:
    """A user without the order-operations permission is 403 (the spec's
    scenario) — and the instruction is unchanged."""
    vp.decision = "IMPLICIT_DENY"
    instruction_id = _seed_instruction(
        db_conn, key="key-failed", state="failed", attempts=5
    )
    as_caller(PM)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/retry"),
        None,
    )
    assert result["statusCode"] == 403
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "failed"  # unchanged
    assert seam.invocations == []


def test_retry_by_system_principal_is_403(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seam: Any
) -> None:
    """A machine never retries a failed instruction (design D10) — even with
    the Cedar action allowed."""
    instruction_id = _seed_instruction(
        db_conn, key="key-failed", state="failed", attempts=5
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{instruction_id}/retry"),
        None,
    )
    assert result["statusCode"] == 403
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "failed"  # unchanged
    assert seam.invocations == []
