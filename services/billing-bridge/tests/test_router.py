"""Unit tests for ``router.py`` (task 4.2): dispatch of every route, 401 TMF
shape with no state change, 403 for an authenticated caller without the
action, 503 when VP is unavailable (fail closed, never open), and
unknown-route 404."""

from __future__ import annotations

import json
from typing import Any

from galaxy_common.testing import make_api_event
from principals import ORDER_OPERATIONS, PM, SUBMITTER_M2M

from billing_bridge import router

BASE = "/tmf-api/billingBridgeManagement/v5"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _charge_start_body() -> dict[str, Any]:
    return {
        "@type": "BillingInstruction",
        "kind": "charge-start",
        "orderId": "po-77",
        "orderItemId": "oi-9",
        "productSpecification": {"id": "spec-billable"},
        "billingAccount": {"id": "ba-77"},
        "chargeStartDate": "2026-12-01",
    }


# ==========================================================================
# Dispatch of every route
# ==========================================================================


def test_every_route_dispatches(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    created = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/billingInstruction",
            headers={"Idempotency-Key": "key-1"},
            body=_charge_start_body(),
        ),
        None,
    )
    assert created["statusCode"] == 201
    instruction_id = _body(created)["id"]

    routes = [
        ("GET", f"{BASE}/billingInstruction", 200),
        ("GET", f"{BASE}/billingInstruction/{instruction_id}", 200),
        ("POST", f"{BASE}/billingInstruction/{instruction_id}/cancel", 409),
        ("GET", f"{BASE}/billingState", 200),
        ("GET", f"{BASE}/billingFallout", 200),
    ]
    for method, path, expected in routes:
        as_caller(SUBMITTER_M2M)
        result = router.handler(make_api_event(method=method, path=path), None)
        assert result["statusCode"] == expected, (method, path, result["body"])
    # The retry route dispatches to the user-principal gate: a system client
    # is 403 (a machine never retries — design D10); an order-operations user
    # reaches the state guard (409 — the instruction is not failed).
    as_caller(SUBMITTER_M2M)
    retry_m2m = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/billingInstruction/{instruction_id}/retry"
        ),
        None,
    )
    assert retry_m2m["statusCode"] == 403
    as_caller(ORDER_OPERATIONS)
    retry_user = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/billingInstruction/{instruction_id}/retry"
        ),
        None,
    )
    assert retry_user["statusCode"] == 409


def test_callback_route_dispatches_without_jwt(db_conn: Any, provider: Any) -> None:
    # The callback route is HMAC-authenticated: a request without signature
    # headers reaches the handler and is rejected 401 InvalidSignature (not
    # the JWT gate's 401 MissingToken).
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/callbacks/billing-bridge",
            body={
                "externalRef": "ch-x",
                "confirmationId": "c-1",
                "result": {"status": "confirmed"},
            },
        ),
        None,
    )
    assert result["statusCode"] == 401
    assert _body(result)["reason"] == "InvalidSignature"


# ==========================================================================
# 401 TMF shape with no state change
# ==========================================================================


def test_unauthenticated_create_is_tmf_401(db_conn: Any, provider: Any) -> None:
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/billingInstruction",
            headers={"Idempotency-Key": "key-1"},
            body=_charge_start_body(),
        ),
        None,
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"
    assert body["reason"]  # non-empty
    assert "billing_instruction" not in db_conn.tables  # no state change


def test_unauthenticated_read_is_tmf_401(db_conn: Any, provider: Any) -> None:
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/billingState"), None
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"
    assert body["reason"]


# ==========================================================================
# 403 for an authenticated caller without the action
# ==========================================================================


def test_authenticated_caller_without_permission_is_403(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/billingInstruction",
            headers={"Idempotency-Key": "key-1"},
            body=_charge_start_body(),
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert _body(result)["code"] == "403"
    assert "billing_instruction" not in db_conn.tables


# ==========================================================================
# 503 when VP is unavailable (fail closed, never open)
# ==========================================================================


def test_vp_unavailable_is_503_fail_closed(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    vp.raises = RuntimeError("VP unavailable")
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/billingInstruction",
            headers={"Idempotency-Key": "key-1"},
            body=_charge_start_body(),
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert "billing_instruction" not in db_conn.tables  # never open


# ==========================================================================
# Unknown-route 404
# ==========================================================================


def test_unknown_route_is_tmf_404(db_conn: Any, provider: Any) -> None:
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/billingNope"), None
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"]


def test_unknown_method_on_known_route_is_404(db_conn: Any, provider: Any) -> None:
    result = router.handler(
        make_api_event(method="DELETE", path=f"{BASE}/billingInstruction"), None
    )
    assert result["statusCode"] == 404
