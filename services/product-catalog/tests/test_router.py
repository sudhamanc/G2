"""Unit tests for the product-catalog router (task 4.1).

Covers the dispatch contract (each route family reaches its per-route handler),
the TMF-shaped 404 for an unknown route, the TM-03 ``X-Correlation-Id`` bound
(> 128 characters → 400) and the handler-side 401 for a missing token.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event

from product_catalog import router, specifications

BASE = "/tmf-api/productCatalogManagement/v5"
COLLECTION = f"{BASE}/productSpecification"


def _spy(name: str, called: list[str]) -> Any:
    def spy(event: dict[str, Any], context: Any) -> dict[str, Any]:
        called.append(name)
        return {"statusCode": 200, "body": "{}", "headers": {}}

    return spy


@pytest.mark.parametrize(
    ("method", "path", "handler_name"),
    [
        ("GET", COLLECTION, "list"),
        ("POST", COLLECTION, "create"),
        ("GET", f"{COLLECTION}/abc-123", "item"),
        ("PATCH", f"{COLLECTION}/abc-123", "item"),
        ("DELETE", f"{COLLECTION}/abc-123", "item"),
        ("POST", f"{COLLECTION}/abc-123/serviceLink", "service_link"),
    ],
)
def test_route_reaches_its_handler(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, handler_name: str
) -> None:
    called: list[str] = []
    handler_map = {
        "list": "list_handler",
        "create": "create_handler",
        "item": "item_handler",
        "service_link": "service_link_handler",
    }
    monkeypatch.setattr(
        specifications, handler_map[handler_name], _spy(handler_name, called)
    )
    result = router.handler(make_api_event(method=method, path=path), None)
    assert called == [handler_name]
    assert result["statusCode"] == 200


@pytest.mark.parametrize(
    "path",
    [
        f"{BASE}/unknownResource",
        f"{BASE}/productSpecification/abc-123/unknownSub",
        f"{BASE}/productSpecification/abc-123/serviceLink/extra",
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


def test_correlation_id_longer_than_128_returns_400() -> None:
    long_id = "a" * 129
    event = make_api_event(
        method="GET", path=COLLECTION, headers={"X-Correlation-Id": long_id}
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    body = json.loads(result["body"])
    assert body["reason"] == "InvalidInput"
    # A fresh correlation id is issued for the response (the oversized one is
    # rejected, never echoed).
    assert result["headers"]["x-correlation-id"] != long_id
    assert len(result["headers"]["x-correlation-id"]) <= 128


def test_correlation_id_at_the_bound_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []
    monkeypatch.setattr(specifications, "list_handler", _spy("list", called))
    event = make_api_event(
        method="GET", path=COLLECTION, headers={"X-Correlation-Id": "a" * 128}
    )
    result = router.handler(event, None)
    assert called == ["list"]
    assert result["statusCode"] == 200


def test_missing_token_returns_401_tmf_error() -> None:
    # No as_caller injection here: the real handler-side authenticate runs and
    # rejects the missing bearer token with a TMF-shaped 401.
    event = make_api_event(method="POST", path=COLLECTION, body={"name": "Spec"})
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    body = json.loads(result["body"])
    assert body["code"] and body["reason"]
    assert result["headers"]["x-correlation-id"]
