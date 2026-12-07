"""Unit tests for the simulator's data endpoints beyond apply: the retrieve
(the polling target — ``GET /{id}``) and the merge-patch (``PATCH /{id}``,
published for TMF conformance), plus the unknown-item 404 and the unknown
order-item-reference 400.
"""

from __future__ import annotations

import json
from typing import Any

from galaxy_common.testing import make_api_event

from inventory_simulator import router
from inventory_simulator.store import InventorySimulatorStore

PRODUCT_PATH = "/tmf-api/productInventory/v4/product"
HEADERS = {"X-Api-Key": "the-api-key", "Idempotency-Key": "key-1"}


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _apply(store: InventorySimulatorStore) -> dict[str, Any]:
    result = router.handler(
        make_api_event(
            method="POST",
            path=PRODUCT_PATH,
            headers=HEADERS,
            body={
                "status": "active",
                "productOrderItem": [{"id": "1"}],
                "productCharacteristic": [
                    {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
                ],
            },
        ),
        None,
    )
    assert result["statusCode"] == 201
    return _body(result)


def test_retrieve_item_by_id(store: InventorySimulatorStore, secrets: Any) -> None:
    """The external reference IS the item id: ``GET /{id}`` returns the item
    with its state and order item reference (the polling target)."""
    item = _apply(store)
    result = router.handler(
        make_api_event(
            method="GET", path=f"{PRODUCT_PATH}/{item['id']}", headers=HEADERS
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == item["id"]
    assert body["status"] == "active"
    assert body["productOrderItem"] == [{"id": "1"}]


def test_retrieve_unknown_item_is_404(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    result = router.handler(
        make_api_event(method="GET", path=f"{PRODUCT_PATH}/inv-nope", headers=HEADERS),
        None,
    )
    assert result["statusCode"] == 404


def test_retrieve_without_api_key_is_401(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    result = router.handler(
        make_api_event(method="GET", path=f"{PRODUCT_PATH}/inv-1"), None
    )
    assert result["statusCode"] == 401


def test_patch_merge_updates_the_item(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """``PATCH /{id}`` (application/merge-patch+json) — published for TMF
    conformance."""
    item = _apply(store)
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{PRODUCT_PATH}/{item['id']}",
            headers={**HEADERS, "Content-Type": "application/merge-patch+json"},
            body={"name": "ott-security-suite", "status": "suspended"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["name"] == "ott-security-suite"
    assert body["status"] == "suspended"
    # The server-managed id is untouched.
    assert body["id"] == item["id"]


def test_patch_unknown_item_is_404(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{PRODUCT_PATH}/inv-nope",
            headers=HEADERS,
            body={"name": "x"},
        ),
        None,
    )
    assert result["statusCode"] == 404


def test_apply_without_order_item_reference_is_400(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    result = router.handler(
        make_api_event(
            method="POST",
            path=PRODUCT_PATH,
            headers=HEADERS,
            body={"status": "active"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "productOrderItem" in _body(result)["message"]


def test_apply_without_idempotency_key_is_400(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    result = router.handler(
        make_api_event(
            method="POST",
            path=PRODUCT_PATH,
            headers={"X-Api-Key": "the-api-key"},
            body={
                "status": "active",
                "productOrderItem": [{"id": "1"}],
            },
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


def test_unknown_route_is_404(store: InventorySimulatorStore) -> None:
    result = router.handler(make_api_event(method="GET", path="/tmf-api/nope"), None)
    assert result["statusCode"] == 404
