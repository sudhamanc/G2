"""Unit tests for ``router.py`` (task 4.2): dispatch of every route, 401 TMF
shape with no state change, 403 for an authenticated caller without the
action, 503 when VP is unavailable, and unknown-route 404.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from principals import PM, SUBMITTER_M2M

from inventory_sync import router
from inventory_sync.config import API_BASE_PATH

BASE = API_BASE_PATH


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _patch_auth(monkeypatch: pytest.MonkeyPatch, *, raises: TmfApiError | None) -> None:
    def fake_authenticate(event: Any, config: Any) -> Any:
        if raises is not None:
            raise raises
        return None

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)


# ==========================================================================
# Dispatch of every route
# ==========================================================================


@pytest.mark.parametrize(
    ("method", "path", "expected_status"),
    [
        ("GET", f"{BASE}/inventoryUpdate", 200),
        ("POST", f"{BASE}/inventoryUpdate", 400),  # no body staged → 400
        ("GET", f"{BASE}/inventoryUpdate/{uuid.uuid4()}", 404),  # unknown id
        ("POST", f"{BASE}/inventoryUpdate/{uuid.uuid4()}/cancel", 404),
        ("POST", f"{BASE}/inventoryUpdate/{uuid.uuid4()}/retry", 404),
        ("GET", f"{BASE}/inventoryProjection", 200),
        ("GET", f"{BASE}/inventoryProjection/{uuid.uuid4()}", 404),
        ("GET", f"{BASE}/inventoryAssignment", 200),
        ("GET", f"{BASE}/inventoryAssignment/product", 404),  # unseeded
        ("PUT", f"{BASE}/inventoryAssignment/product", 400),  # no body
        ("GET", f"{BASE}/inventoryFallout", 200),
        ("GET", f"{BASE}/inventoryFallout/{uuid.uuid4()}", 404),
        ("POST", f"{BASE}/callbacks/inventory-sync", 401),  # no HMAC headers
    ],
)
def test_route_dispatch(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    expected_status: int,
) -> None:
    """Every contract route dispatches to its handler (the status depends on
    the staged auth/seed — the point is that the route matched, not that the
    router answered its own 404)."""
    _patch_auth(monkeypatch, raises=None)
    as_caller(PM)
    result = router.handler(make_api_event(method=method, path=path), None)
    assert result["statusCode"] == expected_status


def test_unknown_route_is_tmf_404(as_caller: Any) -> None:
    as_caller(PM)
    result = router.handler(make_api_event(method="GET", path=f"{BASE}/nope"), None)
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


def test_unknown_method_on_known_route_is_404(as_caller: Any) -> None:
    as_caller(PM)
    result = router.handler(
        make_api_event(method="DELETE", path=f"{BASE}/inventoryUpdate"), None
    )
    assert result["statusCode"] == 404


# ==========================================================================
# 401 TMF shape with no state change
# ==========================================================================


def test_unauthenticated_create_is_tmf_401(
    db_conn: Any, provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_auth(
        monkeypatch,
        raises=TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken"),
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/inventoryUpdate",
            headers={"Idempotency-Key": "key-1"},
            body={"inventoryType": "product"},
        ),
        None,
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"
    # No state change.
    assert db_conn.tables.get("inventory_update", []) == []


def test_unauthenticated_read_is_tmf_401(
    db_conn: Any, provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_auth(
        monkeypatch,
        raises=TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken"),
    )
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/inventoryProjection"), None
    )
    assert result["statusCode"] == 401
    assert _body(result)["reason"] == "MissingToken"


# ==========================================================================
# 403 for an authenticated caller without the action
# ==========================================================================


def test_authenticated_caller_without_permission_is_403(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    moto_table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vp.decision = "EXPLICIT_DENY"
    _patch_auth(monkeypatch, raises=None)
    as_caller(PM)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/inventoryUpdate",
            headers={"Idempotency-Key": "key-1"},
            body={
                "inventoryType": "product",
                "action": "activate",
                "orderId": "order-1",
                "orderItemId": "1",
                "inventory": {
                    "@type": "ProductInventoryInput",
                    "productSpecification": {"id": "spec-1"},
                },
            },
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert _body(result)["reason"] == "Forbidden"
    # No state change.
    assert db_conn.tables.get("inventory_update", []) == []


# ==========================================================================
# 503 when VP is unavailable (fail closed)
# ==========================================================================


def test_vp_unavailable_is_503_fail_closed(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    moto_table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vp.raises = TimeoutError("vp down")
    _patch_auth(monkeypatch, raises=None)
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/inventoryUpdate",
            headers={"Idempotency-Key": "key-1"},
            body={
                "inventoryType": "product",
                "action": "activate",
                "orderId": "order-1",
                "orderItemId": "1",
                "inventory": {
                    "@type": "ProductInventoryInput",
                    "productSpecification": {"id": "spec-1"},
                },
            },
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    # Fail closed: no state change.
    assert db_conn.tables.get("inventory_update", []) == []


def test_reads_keep_working_when_vp_is_down(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reads are auth-only — a VP outage never blocks them (the HLD's NFR)."""
    vp.raises = TimeoutError("vp down")
    _patch_auth(monkeypatch, raises=None)
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/inventoryAssignment"), None
    )
    assert result["statusCode"] == 200
