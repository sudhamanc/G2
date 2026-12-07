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


# ---------------------------------------------------------------------------
# Correlation id on the apply path (REV-IS-6 — m-0217 class)
# ---------------------------------------------------------------------------


def _capture_apply_correlations(
    monkeypatch: Any,
) -> list[str]:
    """Patch ``apply.apply_update`` to record the correlation id the router
    passes (the apply itself is irrelevant to this assertion)."""
    from inventory_simulator import apply

    captured: list[str] = []

    def fake_apply_update(
        inventory_type: str,
        body: dict[str, Any],
        *,
        idempotency_key: str,
        correlation_id: str,
        callback_sender: Any,
    ) -> Any:
        captured.append(correlation_id)
        return apply.ApplyOutcome(status=201, body={"id": "inv-captured"})

    monkeypatch.setattr(apply, "apply_update", fake_apply_update)
    return captured


def _apply_request(headers: dict[str, str]) -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=PRODUCT_PATH,
        headers={**HEADERS, **headers},
        body={
            "status": "active",
            "productOrderItem": [{"id": "1"}],
            "productCharacteristic": [
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
            ],
        },
    )


def test_apply_uses_validated_correlation_not_raw_header(
    store: InventorySimulatorStore,
    secrets: Any,
    monkeypatch: Any,
) -> None:
    """REV-IS-6 (m-0217 class): the apply path uses the correlation id the
    ``tmf_handler`` factory resolved and validated — a malformed inbound
    ``x-correlation-id`` is substituted, never echoed raw."""
    import re

    captured = _capture_apply_correlations(monkeypatch)
    raw = "bad id\nwith junk!"
    result = router.handler(_apply_request({"X-Correlation-Id": raw}), None)
    assert result["statusCode"] == 201
    assert captured[0] != raw
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", captured[0])


def test_apply_passes_valid_correlation_header_through(
    store: InventorySimulatorStore,
    secrets: Any,
    monkeypatch: Any,
) -> None:
    """A well-formed inbound correlation id rides the apply path unchanged
    (the factory validated it — the raw header and the scope agree)."""
    captured = _capture_apply_correlations(monkeypatch)
    result = router.handler(
        _apply_request({"X-Correlation-Id": "corr-abc-123"}), None
    )
    assert result["statusCode"] == 201
    assert captured[0] == "corr-abc-123"
