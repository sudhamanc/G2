"""Unit tests for the product-ordering router (task 4.2).

Covers the dispatch contract (each of the 11 operations reaches its per-route
handler), the TMF-shaped 404 for an unknown route, the handler-side 401 for a
missing token, and the m-0139 lesson: a long ``X-Correlation-Id`` is
**substituted, never rejected** (no 400 at the boundary).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event

from product_ordering import (
    accept,
    cancellation,
    orders,
    relationships,
    reports,
    router,
)

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"


def _spy(name: str, called: list[str]) -> Any:
    def spy(event: dict[str, Any], context: Any) -> dict[str, Any]:
        called.append(name)
        return {"statusCode": 200, "body": "{}", "headers": {}}

    return spy


@pytest.mark.parametrize(
    ("method", "path", "module", "attr", "handler_name"),
    [
        ("GET", COLLECTION, orders, "list_handler", "list"),
        ("POST", COLLECTION, accept, "create_handler", "create"),
        ("GET", f"{COLLECTION}/{ORDER_ID}", orders, "item_handler", "item"),
        ("PATCH", f"{COLLECTION}/{ORDER_ID}", orders, "item_handler", "item"),
        (
            "POST",
            f"{COLLECTION}/{ORDER_ID}/fulfillmentStatusReport",
            reports,
            "report_handler",
            "report",
        ),
        ("POST", f"{COLLECTION}/{ORDER_ID}/hold", reports, "hold_handler", "hold"),
        (
            "POST",
            f"{COLLECTION}/{ORDER_ID}/unhold",
            reports,
            "unhold_handler",
            "unhold",
        ),
        (
            "POST",
            f"{COLLECTION}/{ORDER_ID}/productOrderItemRelationship",
            relationships,
            "relationship_handler",
            "relationships",
        ),
        (
            "GET",
            f"{COLLECTION}/{ORDER_ID}/productOrderItemRelationship",
            relationships,
            "relationship_handler",
            "relationships",
        ),
        (
            "POST",
            f"{BASE}/cancelProductOrder",
            cancellation,
            "cancel_handler",
            "cancel",
        ),
        (
            "GET",
            f"{BASE}/cancelProductOrder/{ORDER_ID}",
            cancellation,
            "cancel_item_handler",
            "cancel_item",
        ),
    ],
)
def test_route_reaches_its_handler(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    module: Any,
    attr: str,
    handler_name: str,
) -> None:
    called: list[str] = []
    monkeypatch.setattr(module, attr, _spy(handler_name, called))
    result = router.handler(make_api_event(method=method, path=path), None)
    assert called == [handler_name]
    assert result["statusCode"] == 200


@pytest.mark.parametrize(
    "path",
    [
        f"{BASE}/unknownResource",
        f"{COLLECTION}/{ORDER_ID}/unknownSub",
        f"{COLLECTION}/{ORDER_ID}/hold/extra",
        f"{BASE}/cancelProductOrder/{ORDER_ID}/extra",
        f"{COLLECTION}/extra/deep",
    ],
)
def test_unknown_route_returns_tmf_404_with_correlation_id(path: str) -> None:
    event = make_api_event(
        method="GET", path=path, headers={"X-Correlation-Id": "corr-xyz"}
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404
    body = json.loads(result["body"])
    assert body["code"] and body["reason"]
    assert result["headers"]["x-correlation-id"] == "corr-xyz"


def test_unsupported_method_on_collection_returns_404() -> None:
    # PUT is not a contract method on the collection.
    result = router.handler(make_api_event(method="PUT", path=COLLECTION), None)
    assert result["statusCode"] == 404


def test_long_correlation_id_is_substituted_never_rejected() -> None:
    """m-0139 lesson: the delivered ``resolve_correlation_id`` substitutes a
    malformed id — the router must NOT answer 400 for a long header."""
    called: list[str] = []
    long_id = "a" * 200
    # Spy on the list handler so the real auth/core does not run.
    original = orders.list_handler
    orders.list_handler = _spy("list", called)
    try:
        event = make_api_event(
            method="GET", path=COLLECTION, headers={"X-Correlation-Id": long_id}
        )
        result = router.handler(event, None)
    finally:
        orders.list_handler = original
    # The router dispatches (no 400 at the boundary); the per-route handler's
    # tmf_handler substitutes the malformed id (proven in py-common).
    assert called == ["list"]
    assert result["statusCode"] == 200


def test_missing_token_returns_401_tmf_error() -> None:
    # No as_caller injection here: the real handler-side authenticate runs and
    # rejects the missing bearer token with a TMF-shaped 401.
    event = make_api_event(
        method="POST", path=COLLECTION, body={"productOrderItem": []}
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    body = json.loads(result["body"])
    assert body["code"] and body["reason"]
    assert result["headers"]["x-correlation-id"]
