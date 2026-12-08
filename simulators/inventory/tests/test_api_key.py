"""Unit tests for the simulator's inbound API-key auth (task 7.3, tm-5 /
TM-IS-05): the comparison against the Secrets-Manager value is
**constant-time** (``hmac.compare_digest``) and a wrong key → TMF-shaped 401
with no state change.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

from galaxy_common.testing import make_api_event

from inventory_simulator import router
from inventory_simulator.store import InventorySimulatorStore

PRODUCT_PATH = "/tmf-api/productInventory/v4/product"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _apply_event(api_key: str | None) -> dict[str, Any]:
    headers: dict[str, str] = {"Idempotency-Key": "key-1"}
    if api_key is not None:
        headers["X-Api-Key"] = api_key
    return make_api_event(
        method="POST",
        path=PRODUCT_PATH,
        headers=headers,
        body={
            "status": "active",
            "productOrderItem": [{"id": "1"}],
            "productCharacteristic": [
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
            ],
        },
    )


def test_wrong_key_is_401_no_state_change(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """A wrong key → TMF-shaped 401, no state change (tm-5 verify)."""
    result = router.handler(_apply_event(api_key="wrong-key"), None)
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"
    assert body["reason"] == "Unauthorized"
    # No state change: nothing applied, no update recorded.
    assert store.list_items()[0] == []
    assert store.list_updates()[1] == 0


def test_missing_key_is_401(store: InventorySimulatorStore, secrets: Any) -> None:
    result = router.handler(_apply_event(api_key=None), None)
    assert result["statusCode"] == 401
    assert store.list_items()[0] == []


def test_correct_key_is_accepted(store: InventorySimulatorStore, secrets: Any) -> None:
    result = router.handler(_apply_event(api_key="the-api-key"), None)
    assert result["statusCode"] == 201
    assert store.list_items()[1] == 1


def test_comparison_is_constant_time() -> None:
    """tm-5 verify: the comparison call is ``hmac.compare_digest`` (code
    review verifies; this pins the module's use of it)."""
    source = inspect.getsource(router._require_api_key)
    assert "hmac.compare_digest" in source
    # The supplied key is never compared with ``==``.
    comparison_lines = [
        line.strip()
        for line in source.splitlines()
        if "supplied" in line and ("compare_digest" in line or "==" in line)
    ]
    assert any("compare_digest" in line for line in comparison_lines)
    assert not any("==" in line for line in comparison_lines)


def test_api_key_value_is_never_returned(
    store: InventorySimulatorStore, secrets: Any, as_caller: Any
) -> None:
    """The control API's config read never returns the key value."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="GET", path="/_sim/inventory/config"), None
    )
    assert result["statusCode"] == 200
    assert "the-api-key" not in result["body"]
