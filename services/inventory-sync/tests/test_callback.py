"""Unit tests for ``callback.py`` (task 4.6): the HMAC callback receiver and
the shared guarded confirmation transaction — wrong/missing/malformed/expired
signature → 401 with no state change, unknown externalRef → 404, redelivered
confirmation → no-op with no second projection change or event (scenario
"Redelivered confirmation is applied once"), and the divergence path
recording log + metric + fallout item with no projection change (TM-IS-02).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.testing import make_api_event

from inventory_sync import callback, router

BASE = "/tmf-api/inventorySyncManagement/v5"
CALLBACK_PATH = f"{BASE}/callbacks/inventory-sync"
RECEIVER_SECRET = "test-receiver-secret"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _sign(
    body_str: str, *, timestamp: str | None = None, secret: str = RECEIVER_SECRET
) -> dict[str, str]:
    ts = timestamp or datetime.now(UTC).isoformat()
    signature = hmac.new(
        secret.encode("utf-8"), f"{ts}.{body_str}".encode(), hashlib.sha256
    ).hexdigest()
    return {"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts}


def _callback_event(
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timestamp: str | None = None,
    secret: str = RECEIVER_SECRET,
) -> dict[str, Any]:
    body_str = json.dumps(payload)
    sig_headers = _sign(body_str, timestamp=timestamp, secret=secret)
    if headers is not None:
        sig_headers.update(headers)
    return make_api_event(
        method="POST", path=CALLBACK_PATH, headers=sig_headers, body=payload
    )


def _seed_sent_update(db_conn: Any, *, external_ref: str = "inv-1") -> str:
    from datetime import UTC, datetime

    update_id = str(uuid.uuid4())
    db_conn.seed(
        "inventory_update",
        [
            {
                "id": update_id,
                "idempotency_key": "key-1",
                "inventory_type": "product",
                "action": "activate",
                "order_id": "order-1",
                "order_item_id": "1",
                "site_id": "site-a",
                "inventory_item_id": None,
                "payload": {
                    "inventoryType": "product",
                    "action": "activate",
                    "orderId": "order-1",
                    "orderItemId": "1",
                    "siteId": "site-a",
                    "inventory": {
                        "@type": "ProductInventoryInput",
                        "productSpecification": {"id": "spec-1"},
                    },
                },
                "state": "sent",
                "attempts": 1,
                "assigned_system_id": "inventory-simulator",
                "external_ref": external_ref,
                "last_error": None,
                "confirmation_id": None,
                "created_at": datetime(2026, 12, 6, 18, 0, tzinfo=UTC),
                "updated_at": datetime(2026, 12, 6, 18, 0, 1, tzinfo=UTC),
                "sent_at": datetime(2026, 12, 6, 18, 0, 1, tzinfo=UTC),
                "confirmed_at": None,
                "cancelled_at": None,
                "confirm_by": datetime(2026, 12, 6, 18, 1, tzinfo=UTC),
            }
        ],
    )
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
    return update_id


def _confirmation_payload(external_ref: str = "inv-1") -> dict[str, Any]:
    return {
        "externalRef": external_ref,
        "confirmationId": "conf-1",
        "result": {"status": "confirmed", "completedAt": "2026-12-06T18:00:02Z"},
    }


# ==========================================================================
# Signature verification
# ==========================================================================


def test_missing_signature_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_update(db_conn)
    event = make_api_event(
        method="POST",
        path=CALLBACK_PATH,
        headers={"X-Galaxy-Timestamp": datetime.now(UTC).isoformat()},
        body=_confirmation_payload(),
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    assert _body(result)["reason"] == "InvalidSignature"
    # No state change.
    assert db_conn.tables["inventory_update"][0]["state"] == "sent"


def test_wrong_signature_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_update(db_conn)
    event = _callback_event(
        _confirmation_payload(), headers={"X-Galaxy-Signature": "deadbeef"}
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    assert _body(result)["reason"] == "InvalidSignature"
    assert db_conn.tables["inventory_update"][0]["state"] == "sent"


def test_signature_with_wrong_secret_is_401(
    db_conn: Any, provider: Any, secrets: Any
) -> None:
    _seed_sent_update(db_conn)
    event = _callback_event(_confirmation_payload(), secret="wrong-secret")
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    assert db_conn.tables["inventory_update"][0]["state"] == "sent"


def test_malformed_timestamp_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_update(db_conn)
    event = _callback_event(
        _confirmation_payload(), headers={"X-Galaxy-Timestamp": "not-a-time"}
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 401


def test_expired_signature_is_401(db_conn: Any, provider: Any, secrets: Any) -> None:
    """The 5-minute replay window."""
    _seed_sent_update(db_conn)
    old = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    event = _callback_event(_confirmation_payload(), timestamp=old)
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    assert db_conn.tables["inventory_update"][0]["state"] == "sent"


def test_constant_time_comparison_is_used() -> None:
    """TM-IS/T-9: the comparison call is ``hmac.compare_digest`` (code review
    verifies; this pins the module's use of it)."""
    import inspect

    source = inspect.getsource(callback.verify_callback_signature)
    assert "hmac.compare_digest" in source
    # The signature comparison goes through compare_digest — the only
    # comparison of the computed and supplied signatures.
    comparison_lines = [
        line.strip()
        for line in source.splitlines()
        if "signature" in line and ("compare_digest" in line or "==" in line)
    ]
    assert any("compare_digest" in line for line in comparison_lines)
    assert not any("==" in line for line in comparison_lines)


# ==========================================================================
# Correlation and idempotency
# ==========================================================================


def test_unknown_external_ref_is_404(db_conn: Any, provider: Any, secrets: Any) -> None:
    _seed_sent_update(db_conn)
    event = _callback_event(_confirmation_payload(external_ref="inv-unknown"))
    result = router.handler(event, None)
    assert result["statusCode"] == 404
    assert db_conn.tables["inventory_update"][0]["state"] == "sent"


def test_confirmation_applies(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any
) -> None:
    update_id = _seed_sent_update(db_conn)
    event = _callback_event(_confirmation_payload())
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["applied"] is True
    assert body["instructionId"] == update_id
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "confirmed"
    assert update["confirmation_id"] == "conf-1"
    projection = db_conn.tables["inventory_projection"][0]
    assert projection["state"] == "active"
    assert projection["in_flight_update_id"] is None
    # Two events: the instruction state change + the type event.
    assert len(publisher.published) == 2
    types = {env["type"] for env in publisher.published}
    assert types == {
        "galaxy.inventory-sync.InventoryUpdateStateChangeEvent",
        "galaxy.inventory-sync.ProductStateChangeEvent",
    }


def test_redelivered_confirmation_is_applied_once(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any
) -> None:
    """The spec scenario: a redelivered confirmation is a no-op — the
    projection state and the confirmation timestamp are unchanged, no second
    event."""
    _seed_sent_update(db_conn)
    first = router.handler(_callback_event(_confirmation_payload()), None)
    assert first["statusCode"] == 200
    assert _body(first)["applied"] is True
    projection_after_first = dict(db_conn.tables["inventory_projection"][0])
    published_after_first = len(publisher.published)

    second = router.handler(_callback_event(_confirmation_payload()), None)
    assert second["statusCode"] == 200
    assert _body(second)["applied"] is False
    # No second projection change, no second event.
    assert db_conn.tables["inventory_projection"][0] == projection_after_first
    assert len(publisher.published) == published_after_first


def test_malformed_callback_body_is_400(
    db_conn: Any, provider: Any, secrets: Any
) -> None:
    _seed_sent_update(db_conn)
    event = _callback_event({"externalRef": "inv-1"})  # no confirmationId/result
    result = router.handler(event, None)
    assert result["statusCode"] == 400


# ==========================================================================
# Failed result classification
# ==========================================================================


def test_failed_retryable_result_keeps_sent(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any
) -> None:
    _seed_sent_update(db_conn)
    payload = {
        "externalRef": "inv-1",
        "confirmationId": "conf-1",
        "result": {
            "status": "failed",
            "error": {"retryable": True, "message": "read timeout"},
        },
    }
    result = router.handler(_callback_event(payload), None)
    assert result["statusCode"] == 200
    assert db_conn.tables["inventory_update"][0]["state"] == "sent"
    assert publisher.published == []


def test_failed_permanent_result_marks_failed(
    db_conn: Any, provider: Any, secrets: Any, publisher: Any
) -> None:
    _seed_sent_update(db_conn)
    payload = {
        "externalRef": "inv-1",
        "confirmationId": "conf-1",
        "result": {
            "status": "failed",
            "error": {"retryable": False, "message": "rejected by the SoT"},
        },
    }
    result = router.handler(_callback_event(payload), None)
    assert result["statusCode"] == 200
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "failed"
    assert update["last_error"] == "rejected by the SoT"
    fallout = db_conn.tables.get("inventory_fallout", [])
    assert len(fallout) == 1
    assert fallout[0]["reason"] == "rejected by the SoT"


# ==========================================================================
# Divergence recording (TM-IS-02)
# ==========================================================================


def test_divergence_when_instruction_cancelled(
    db_conn: Any,
    provider: Any,
    secrets: Any,
    publisher: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A guarded confirmation finding the instruction ``cancelled`` records
    the divergence: structured log + ``InventorySyncDivergence`` metric +
    fallout item ``sot-applied-instruction-cancelled`` — no projection change,
    no state-change event, no-op 200 to the caller."""
    from datetime import UTC, datetime

    _seed_sent_update(db_conn)
    # The instruction was cancelled while the dispatch was in flight.
    db_conn.tables["inventory_update"][0]["state"] = "cancelled"
    db_conn.tables["inventory_update"][0]["cancelled_at"] = datetime.now(UTC)
    projection_before = dict(db_conn.tables["inventory_projection"][0])

    event = _callback_event(_confirmation_payload())
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert _body(result)["applied"] is False

    # The divergence fallout item names the order item and system.
    fallout = db_conn.tables.get("inventory_fallout", [])
    assert len(fallout) == 1
    assert fallout[0]["reason"] == "sot-applied-instruction-cancelled"
    assert fallout[0]["order_item_id"] == "1"
    assert fallout[0]["system_id"] == "inventory-simulator"
    # No projection change, no state-change event.
    assert db_conn.tables["inventory_projection"][0] == projection_before
    assert publisher.published == []
    # The structured log carries the divergence.
    assert any(
        "cancelled instruction" in record.getMessage() for record in caplog.records
    )
