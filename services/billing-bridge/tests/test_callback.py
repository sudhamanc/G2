"""Unit tests for the callback receiver (task 4.6) — wrong/missing/malformed/
expired signature → 401 with no state change, unknown externalRef → 404,
"Redelivered confirmation is applied once" (no-op, no second projection change
or event), the charge-stop-failure-keeps-active path, and the two-row
confirmation transaction."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from galaxy_common.testing import make_api_event

from billing_bridge import router

BASE = "/tmf-api/billingBridgeManagement/v5"
CALLBACK_PATH = f"{BASE}/callbacks/billing-bridge"
RECEIVER_SECRET = "test-receiver-secret"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _sign(
    body: str, *, timestamp: str | None = None, secret: str = RECEIVER_SECRET
) -> tuple[str, str]:
    ts = timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    signature = hmac.new(
        secret.encode(), f"{ts}.{body}".encode(), hashlib.sha256
    ).hexdigest()
    return ts, signature


def _callback_event(payload: dict[str, Any], *, sign: bool = True) -> dict[str, Any]:
    raw = json.dumps(payload)
    headers: dict[str, str] = {}
    if sign:
        ts, signature = _sign(raw)
        headers["X-Galaxy-Signature"] = signature
        headers["X-Galaxy-Timestamp"] = ts
    return make_api_event(
        method="POST", path=CALLBACK_PATH, headers=headers, body=payload
    )


def _seed_sent_instruction(db_conn: Any, *, external_ref: str = "ch-x") -> str:
    instruction_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    db_conn.seed(
        "billing_instruction",
        [
            {
                "id": instruction_id,
                "idempotency_key": "key-1",
                "kind": "charge-start",
                "state": "sent",
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "product_specification_id": "spec-billable",
                "billing_account_id": "ba-77",
                "charge_start_date": "2026-12-01",
                "system_id": "nrm-simulator",
                "external_charge_ref": external_ref,
                "attempts": 1,
                "last_error": None,
                "confirmation_id": None,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "sent_at": now.isoformat(),
                "confirmed_at": None,
                "cancelled_at": None,
                "confirm_by": (now + timedelta(minutes=2)).isoformat(),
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
                "state": "pending",
                "last_transition_at": now.isoformat(),
                "external_charge_ref": None,
                "in_flight_instruction_id": instruction_id,
                "in_flight_instruction_kind": "charge-start",
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ],
    )
    return instruction_id


_CONFIRM_PAYLOAD = {
    "externalRef": "ch-x",
    "confirmationId": "conf-1",
    "result": {"status": "confirmed", "data": {"chargeId": "ch-x", "status": "active"}},
}


# ==========================================================================
# Signature rejection (401, no state change)
# ==========================================================================


def test_missing_signature_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_instruction(db_conn)
    result = router.handler(_callback_event(_CONFIRM_PAYLOAD, sign=False), None)
    assert result["statusCode"] == 401
    assert _body(result)["reason"] == "InvalidSignature"
    # No state change.
    assert db_conn.tables["billing_instruction"][0]["state"] == "sent"


def test_wrong_signature_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_instruction(db_conn)
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = router.handler(
        make_api_event(
            method="POST",
            path=CALLBACK_PATH,
            headers={
                "X-Galaxy-Signature": "f" * 64,  # well-formed but wrong
                "X-Galaxy-Timestamp": ts,
            },
            body=_CONFIRM_PAYLOAD,
        ),
        None,
    )
    assert result["statusCode"] == 401
    assert db_conn.tables["billing_instruction"][0]["state"] == "sent"


def test_malformed_signature_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_instruction(db_conn)
    result = router.handler(
        make_api_event(
            method="POST",
            path=CALLBACK_PATH,
            headers={"X-Galaxy-Signature": "not-hex", "X-Galaxy-Timestamp": "garbage"},
            body=_CONFIRM_PAYLOAD,
        ),
        None,
    )
    assert result["statusCode"] == 401
    assert db_conn.tables["billing_instruction"][0]["state"] == "sent"


def test_expired_signature_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_instruction(db_conn)
    old = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts, signature = _sign(json.dumps(_CONFIRM_PAYLOAD), timestamp=old)
    result = router.handler(
        make_api_event(
            method="POST",
            path=CALLBACK_PATH,
            headers={"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts},
            body=_CONFIRM_PAYLOAD,
        ),
        None,
    )
    assert result["statusCode"] == 401
    assert db_conn.tables["billing_instruction"][0]["state"] == "sent"


def test_epoch_timestamp_signature_is_accepted(
    db_conn: Any, provider: Any, secrets: Any
) -> None:
    """deploy-2 (m-1063): the hub's delivery signs with **Unix epoch seconds**
    — an epoch-timestamped confirmation verifies and applies (the ISO-only
    parser rejected the hub's real delivery with 401)."""
    import time

    _seed_sent_instruction(db_conn)
    raw = json.dumps(_CONFIRM_PAYLOAD)
    ts = str(int(time.time()))
    signature = hmac.new(
        RECEIVER_SECRET.encode(), f"{ts}.{raw}".encode(), hashlib.sha256
    ).hexdigest()
    result = router.handler(
        make_api_event(
            method="POST",
            path=CALLBACK_PATH,
            headers={"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts},
            body=_CONFIRM_PAYLOAD,
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["applied"] is True


def test_expired_epoch_timestamp_is_401(
    db_conn: Any, provider: Any, secrets: Any
) -> None:
    """The replay window applies to the epoch format too."""
    import time

    _seed_sent_instruction(db_conn)
    raw = json.dumps(_CONFIRM_PAYLOAD)
    ts = str(int(time.time()) - 600)
    signature = hmac.new(
        RECEIVER_SECRET.encode(), f"{ts}.{raw}".encode(), hashlib.sha256
    ).hexdigest()
    result = router.handler(
        make_api_event(
            method="POST",
            path=CALLBACK_PATH,
            headers={"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts},
            body=_CONFIRM_PAYLOAD,
        ),
        None,
    )
    assert result["statusCode"] == 401
    assert db_conn.tables["billing_instruction"][0]["state"] == "sent"


# ==========================================================================
# Unknown externalRef → 404
# ==========================================================================


def test_unknown_external_ref_is_404(db_conn: Any, provider: Any, secrets: Any) -> None:
    result = router.handler(_callback_event(_CONFIRM_PAYLOAD), None)
    assert result["statusCode"] == 404


# ==========================================================================
# Confirmation applied + redelivery is a no-op
# ==========================================================================


def test_confirmation_applies_with_two_event_rows(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any
) -> None:
    instruction_id = _seed_sent_instruction(db_conn)
    result = router.handler(_callback_event(_CONFIRM_PAYLOAD), None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["applied"] is True
    assert body["instructionId"] == instruction_id
    # The instruction is confirmed; the billing state is active with the ref.
    assert db_conn.tables["billing_instruction"][0]["state"] == "confirmed"
    state_row = db_conn.tables["billing_state"][0]
    assert state_row["state"] == "active"
    assert state_row["external_charge_ref"] == "ch-x"
    assert state_row["in_flight_instruction_id"] is None
    # TWO outbox rows: the instruction state change + the customer-bill change.
    types = [env["type"] for env in publisher.published]
    assert types == [
        "galaxy.billing-bridge.BillingInstructionStateChangeEvent",
        "galaxy.billing-bridge.CustomerBillStateChangeEvent",
    ]


def test_redelivered_confirmation_is_applied_once(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any
) -> None:
    """The spec's scenario: the same confirmation delivered again is a no-op —
    the billing state and the confirmation timestamp are unchanged, no second
    event."""
    _seed_sent_instruction(db_conn)
    first = router.handler(_callback_event(_CONFIRM_PAYLOAD), None)
    assert first["statusCode"] == 200
    assert _body(first)["applied"] is True
    confirmed_at = db_conn.tables["billing_instruction"][0]["confirmed_at"]
    state_after_first = dict(db_conn.tables["billing_state"][0])
    published_after_first = len(publisher.published)

    second = router.handler(_callback_event(_CONFIRM_PAYLOAD), None)
    assert second["statusCode"] == 200
    assert _body(second)["applied"] is False
    # Unchanged.
    assert db_conn.tables["billing_instruction"][0]["confirmed_at"] == confirmed_at
    assert db_conn.tables["billing_state"][0] == state_after_first
    assert len(publisher.published) == published_after_first


def test_redelivered_start_callback_never_confirms_a_sent_stop(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any
) -> None:
    """CR-BB-02: a confirmed charge-start and its sent charge-stop share the
    charge ref. A redelivered start-confirmation callback correlates to the
    START (the redelivery no-op) — it must never confirm the sent STOP, which
    would move the billing state to ``stopped`` while the charge is still
    active in the billing system."""
    now = datetime.now(UTC)
    start_id = str(uuid.uuid4())
    stop_id = str(uuid.uuid4())
    db_conn.seed(
        "billing_instruction",
        [
            {
                "id": start_id,
                "idempotency_key": "key-start",
                "kind": "charge-start",
                "state": "confirmed",
                "order_id": "po-77",
                "order_item_id": "oi-9",
                "product_specification_id": "spec-billable",
                "billing_account_id": "ba-77",
                "charge_start_date": "2026-12-01",
                "system_id": "nrm-simulator",
                "external_charge_ref": "ch-x",
                "attempts": 1,
                "last_error": None,
                "confirmation_id": "conf-1",
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "sent_at": now.isoformat(),
                "confirmed_at": now.isoformat(),
                "cancelled_at": None,
                "confirm_by": None,
            },
            {
                "id": stop_id,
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
                "created_at": (now + timedelta(minutes=1)).isoformat(),
                "updated_at": (now + timedelta(minutes=1)).isoformat(),
                "sent_at": (now + timedelta(minutes=1)).isoformat(),
                "confirmed_at": None,
                "cancelled_at": None,
                "confirm_by": (now + timedelta(minutes=3)).isoformat(),
            },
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
                "state": "active",
                "last_transition_at": now.isoformat(),
                "external_charge_ref": "ch-x",
                "in_flight_instruction_id": stop_id,
                "in_flight_instruction_kind": "charge-stop",
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ],
    )
    published_before = len(publisher.published)

    result = router.handler(_callback_event(_CONFIRM_PAYLOAD), None)

    assert result["statusCode"] == 200
    body = _body(result)
    # The redelivered start confirmation is a no-op on the START ...
    assert body["applied"] is False
    assert body["instructionId"] == start_id
    # ... and the sent STOP is untouched (still sent, not confirmed).
    rows = {row["id"]: row for row in db_conn.tables["billing_instruction"]}
    assert rows[start_id]["state"] == "confirmed"
    assert rows[stop_id]["state"] == "sent"
    # The billing state KEPT active (the charge is still running).
    assert db_conn.tables["billing_state"][0]["state"] == "active"
    # No second event (the redelivery emits nothing).
    assert len(publisher.published) == published_before


# ==========================================================================
# Charge-stop failure keeps the charge active
# ==========================================================================


def test_charge_stop_failure_keeps_active(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any, monkeypatch: Any
) -> None:
    """A charge-stop failure keeps the billing state ``active`` (the charge is
    still running, the stop failed) — design §3.5."""
    monkeypatch.setenv("GALAXY_BILLING_MAX_ATTEMPTS", "1")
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
                "confirm_by": (now + timedelta(minutes=2)).isoformat(),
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
                "state": "active",
                "last_transition_at": now.isoformat(),
                "external_charge_ref": "ch-x",
                "in_flight_instruction_id": instruction_id,
                "in_flight_instruction_kind": "charge-stop",
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ],
    )
    payload = {
        "externalRef": "ch-x",
        "confirmationId": "conf-stop",
        "result": {
            "status": "failed",
            "error": {"code": "target-4xx", "message": "stop rejected"},
        },
    }
    result = router.handler(_callback_event(payload), None)
    assert result["statusCode"] == 200
    # The instruction failed; the billing state KEPT active; fallout recorded.
    assert db_conn.tables["billing_instruction"][0]["state"] == "failed"
    assert db_conn.tables["billing_state"][0]["state"] == "active"
    assert db_conn.tables["billing_state"][0]["in_flight_instruction_id"] is None
    assert len(db_conn.tables["billing_fallout"]) == 1
    # The failure is announced through the instruction event (no customer-bill
    # event — not a confirmed change).
    types = [env["type"] for env in publisher.published]
    assert types == ["galaxy.billing-bridge.BillingInstructionStateChangeEvent"]
    assert (
        publisher.published[0]["data"]["event"]["billingInstruction"]["lastError"]
        == "target-4xx: stop rejected"
    )
