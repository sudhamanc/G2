"""Unit tests for the router dispatch + auth wiring (task 4.2).

Covers: dispatch of every route, the TMF-shaped 401 with no state change, the
403 for an authenticated caller without the action, the 503 when the policy
service is unavailable (fail closed), and the unknown-route 404.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from principals import M2M, ORDER_OPERATIONS, PM

from service_ordering import router

BASE = "/tmf-api/serviceOrderingManagement/v5"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


# ==========================================================================
# Dispatch of every route
# ==========================================================================


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE}/serviceOrder"),
        ("GET", f"{BASE}/serviceOrder/00000000-0000-4000-8000-000000000001"),
        ("PATCH", f"{BASE}/serviceOrder/00000000-0000-4000-8000-000000000001"),
        (
            "POST",
            f"{BASE}/serviceOrder/00000000-0000-4000-8000-000000000001/fulfillmentStatusReport",
        ),
        ("POST", f"{BASE}/serviceOrder/00000000-0000-4000-8000-000000000001/hold"),
        ("POST", f"{BASE}/serviceOrder/00000000-0000-4000-8000-000000000001/unhold"),
        ("POST", f"{BASE}/decomposition"),
        ("GET", f"{BASE}/decomposition/00000000-0000-4000-8000-000000000001"),
        ("POST", f"{BASE}/cancelServiceOrder"),
        ("GET", f"{BASE}/cancelServiceOrder/00000000-0000-4000-8000-000000000001"),
    ],
)
def test_every_route_dispatches_to_a_handler(method: str, path: str) -> None:
    """Every contract route dispatches to its per-route handler (a known
    route is never the router's unknown-route 404)."""
    assert router._match_handler(path, method) is not None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE}/bogusResource"),
        ("DELETE", f"{BASE}/serviceOrder"),
        ("POST", f"{BASE}/serviceOrder"),  # no direct create
        ("GET", f"{BASE}/serviceOrder/00000000-0000-4000-8000-000000000001/hold"),
        ("PUT", f"{BASE}/decomposition"),
    ],
)
def test_unmatched_routes_have_no_handler(method: str, path: str) -> None:
    assert router._match_handler(path, method) is None


def test_unknown_route_is_tmf_404(as_caller: Any, dsql: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/bogusResource"), None
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


def test_unknown_method_on_a_known_path_is_404(as_caller: Any, dsql: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="DELETE", path=f"{BASE}/serviceOrder"), None
    )
    assert result["statusCode"] == 404


# ==========================================================================
# Authentication (TM-02 — required-by-default)
# ==========================================================================


def test_missing_token_is_401_tmf_shape_no_state_change(
    dsql: Any, vp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spec scenario: a client without a token is rejected 401 with a
    TMF-shaped body (code + reason non-empty) and no service orders are
    created."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def raise_401(event: Any, config: Any) -> Any:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION, reason="MissingToken", message="token required"
        )

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_401)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": "a1b2c3d4-0000-4000-8000-000000000001"},
            headers={"Idempotency-Key": "k1"},
        ),
        None,
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"]
    assert body["reason"]
    assert dsql.tables.get("service_order", []) == []


# ==========================================================================
# Authorization (fail-closed Cedar)
# ==========================================================================


def test_authenticated_caller_without_the_action_is_403(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    """The spec scenario: an authenticated caller without the
    service-ordering authorization is forbidden 403, no state change."""
    as_caller(PM)  # customerProjectManager — no manageServiceOrder
    vp.decision = "IMPLICIT_DENY"
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": "a1b2c3d4-0000-4000-8000-000000000001"},
            headers={"Idempotency-Key": "k1"},
        ),
        None,
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert dsql.tables.get("service_order", []) == []


def test_policy_service_unavailable_is_503_fail_closed(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    """VP unavailable → 503 (fail closed — access is never granted without an
    explicit allow)."""
    as_caller(ORDER_OPERATIONS)
    vp.raises = RuntimeError("VP timeout")
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": "a1b2c3d4-0000-4000-8000-000000000001"},
            headers={"Idempotency-Key": "k1"},
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert dsql.tables.get("service_order", []) == []


def test_reads_require_no_cedar_call(as_caller: Any, dsql: Any, vp: Any) -> None:
    """Reads make the collection gate decision: a policy deny returns 403
    before any load (no longer 200 with zero VP calls — scope-order-reads-to-
    assigned-customers, spec › A policy-denied caller cannot read service
    orders)."""
    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/serviceOrder"), None
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert set(body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    # The gate decision was made (and denied) before any order load.
    assert len(vp.calls) == 1
    assert vp.calls[0]["action"]["actionId"] == "readServiceOrderData"
    assert vp.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert dsql.sql_for("FROM service_order") == []
    audit = dsql.tables.get("identity_audit_entry", [])
    assert len(audit) == 1
    assert audit[0]["action"] == "request.denied"
    assert audit[0]["outcome"] == "denied"
    assert audit[0]["target"] == "ServiceOrderCollection"


def test_authorized_machine_caller_is_accepted(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    product_orders: Any,
    catalog: Any,
    moto_table: Any,
    publisher: Any,
) -> None:
    """The spec scenario: an authenticated caller authorized for service
    ordering submits a valid decomposition command and it succeeds."""
    as_caller(M2M)
    vp.decision = "ALLOW"
    product_orders.orders["a1b2c3d4-0000-4000-8000-000000000001"] = {
        "id": "a1b2c3d4-0000-4000-8000-000000000001",
        "state": "acknowledged",
        "productOrderItem": [
            {
                "id": "1",
                "product": {
                    "productSpecification": {
                        "id": "6b1c2d3e-0000-4000-8000-000000000001"
                    }
                },
            }
        ],
        "place": [{"id": "site-a"}],
    }
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/decomposition",
            body={"productOrderId": "a1b2c3d4-0000-4000-8000-000000000001"},
            headers={"Idempotency-Key": "k1"},
        ),
        None,
    )
    assert result["statusCode"] == 201
