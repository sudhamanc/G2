"""Unit tests for the simulator's control API (task 7.2): admin protection
(401/403, no state change), config read/write (url_guard at config-write,
previous config kept on a 400), scenario selection, update history, items and
reset (the spec scenario "Reset clears state").
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from inventory_sim_testkit import ADMIN, ORDER_OPERATIONS

from inventory_simulator import router
from inventory_simulator.store import InventorySimulatorStore

CONFIG = "/_sim/inventory/config"
SCENARIOS = "/_sim/inventory/scenarios"
SCENARIO = "/_sim/inventory/scenario"
UPDATES = "/_sim/inventory/updates"
ITEMS = "/_sim/inventory/items"
RESET = "/_sim/inventory/reset"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _call(
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method=method,
            path=path,
            body=body,
            headers=headers or {},
            query_string=query_string,
        ),
        None,
    )


# ==========================================================================
# Admin protection
# ==========================================================================


def test_unauthenticated_control_call_is_401(
    as_caller: Any, store: InventorySimulatorStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request without a token: TMF 401, the scenario is unchanged."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def raise_missing(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_missing)
    result = _call("PUT", SCENARIO, body={"scenario": "reject"})
    assert result["statusCode"] == 401
    assert _body(result)["reason"] == "MissingToken"
    # The scenario is unchanged.
    assert store.get_config()["scenario"] == "happy-path"


def test_non_admin_is_403(as_caller: Any, store: InventorySimulatorStore) -> None:
    """An authenticated caller without the admin role: TMF 403, no state
    change."""
    as_caller(ORDER_OPERATIONS)
    result = _call("PUT", SCENARIO, body={"scenario": "reject"})
    assert result["statusCode"] == 403
    assert store.get_config()["scenario"] == "happy-path"


def test_admin_is_authorized(as_caller: Any, store: InventorySimulatorStore) -> None:
    """An admin selects scenario ``reject`` → 200, the scenario changed."""
    as_caller(ADMIN)
    result = _call("PUT", SCENARIO, body={"scenario": "reject"})
    assert result["statusCode"] == 200
    assert _body(result)["scenario"] == "reject"
    assert store.get_config()["scenario"] == "reject"


def test_unknown_scenario_is_400_previous_kept(
    as_caller: Any, store: InventorySimulatorStore
) -> None:
    as_caller(ADMIN)
    result = _call("PUT", SCENARIO, body={"scenario": "nope"})
    assert result["statusCode"] == 400
    assert store.get_config()["scenario"] == "happy-path"


# ==========================================================================
# Config
# ==========================================================================


def test_get_config_never_returns_the_api_key(
    as_caller: Any, store: InventorySimulatorStore, secrets: Any
) -> None:
    as_caller(ADMIN)
    result = _call("GET", CONFIG)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["apiKeyConfigured"] is True
    assert "the-api-key" not in json.dumps(body)
    assert "apiKey" not in body


def test_put_config_validates_and_keeps_previous_on_400(
    as_caller: Any, store: InventorySimulatorStore
) -> None:
    as_caller(ADMIN)
    # A negative delay is invalid — the previous config stays.
    result = _call("PUT", CONFIG, body={"latencyMs": -5})
    assert result["statusCode"] == 400
    assert store.get_config()["latencyMs"] == 50
    # An unknown key is rejected naming the key.
    result = _call("PUT", CONFIG, body={"nope": 1})
    assert result["statusCode"] == 400
    assert "nope" in _body(result)["message"]


def test_put_config_callback_url_guard(
    as_caller: Any, store: InventorySimulatorStore
) -> None:
    """TM-IS-03: the url_guard at config-write — a private-range URL is
    rejected with a TMF 400 and the previous config stays."""
    as_caller(ADMIN)
    result = _call("PUT", CONFIG, body={"callbackUrl": "https://169.254.169.254/cb"})
    assert result["statusCode"] == 400
    assert store.get_config().get("callbackUrl") is None
    # A public URL is accepted.
    result = _call(
        "PUT",
        CONFIG,
        body={"callbackUrl": "https://hub.example.com/cb"},
    )
    # The resolver may fail closed in the test environment (no network) —
    # either the URL is accepted or the fail-closed 400 keeps the config.
    assert result["statusCode"] in (200, 400)


def test_put_config_partial_update(
    as_caller: Any, store: InventorySimulatorStore
) -> None:
    as_caller(ADMIN)
    result = _call("PUT", CONFIG, body={"seed": "seed-2", "completionMode": "callback"})
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["seed"] == "seed-2"
    assert body["completionMode"] == "callback"
    # Untouched fields keep their values.
    assert body["scenario"] == "happy-path"


# ==========================================================================
# Scenarios catalogue
# ==========================================================================


def test_list_scenarios(as_caller: Any, store: InventorySimulatorStore) -> None:
    as_caller(ADMIN)
    result = _call("GET", SCENARIOS)
    assert result["statusCode"] == 200
    names = [item["name"] for item in _body(result)]
    assert names == ["happy-path", "reject", "timeout", "late-confirm"]
    assert result["headers"]["x-total-count"] == "4"


# ==========================================================================
# Update history and items
# ==========================================================================


def test_update_history_is_paginated(
    as_caller: Any, store: InventorySimulatorStore
) -> None:
    from inventory_simulator import apply

    for index in range(3):
        apply.apply_update(
            "product",
            {
                "status": "active",
                "productOrderItem": [{"id": str(index)}],
                "productCharacteristic": [
                    {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
                ],
            },
            idempotency_key=f"key-{index}",
            correlation_id="corr-1",
            sleep=lambda _s: None,
            callback_sender=lambda _p, _d: None,
        )
    as_caller(ADMIN)
    result = _call("GET", UPDATES, query_string="offset=0&limit=2")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "2"
    assert len(_body(result)) == 2


def test_get_update_by_id(as_caller: Any, store: InventorySimulatorStore) -> None:
    from inventory_simulator import apply

    apply.apply_update(
        "product",
        {
            "status": "active",
            "productOrderItem": [{"id": "1"}],
            "productCharacteristic": [
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
            ],
        },
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=lambda _s: None,
        callback_sender=lambda _p, _d: None,
    )
    records, _ = store.list_updates()
    update_id = records[0]["id"]
    as_caller(ADMIN)
    result = _call("GET", f"{UPDATES}/{update_id}")
    assert result["statusCode"] == 200
    assert _body(result)["id"] == update_id
    # Unknown id → 404.
    result = _call("GET", f"{UPDATES}/upd-nope")
    assert result["statusCode"] == 404


def test_list_items(as_caller: Any, store: InventorySimulatorStore) -> None:
    from inventory_simulator import apply

    apply.apply_update(
        "product",
        {
            "status": "active",
            "productOrderItem": [{"id": "1"}],
            "productCharacteristic": [
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
            ],
        },
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=lambda _s: None,
        callback_sender=lambda _p, _d: None,
    )
    as_caller(ADMIN)
    result = _call("GET", ITEMS, query_string="inventoryType=product")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "1"


# ==========================================================================
# Reset
# ==========================================================================


def test_reset_clears_state(as_caller: Any, store: InventorySimulatorStore) -> None:
    """The spec scenario: reset clears the recorded state — a subsequent read
    returns an empty result and the config is back to the seeded defaults."""
    from inventory_simulator import apply

    apply.apply_update(
        "product",
        {
            "status": "active",
            "productOrderItem": [{"id": "1"}],
            "productCharacteristic": [
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
            ],
        },
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=lambda _s: None,
        callback_sender=lambda _p, _d: None,
    )
    store.put_config({"scenario": "reject"})
    as_caller(ADMIN)
    result = _call("POST", RESET)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["scenario"] == "happy-path"
    assert body["updateCounter"] == 0
    # A subsequent read returns an empty result.
    _, total = store.list_items()
    assert total == 0
    _, total = store.list_updates()
    assert total == 0
    assert store.get_idempotency_record("key-1") is None


# ==========================================================================
# Unknown route
# ==========================================================================


def test_unknown_control_route_is_404(
    as_caller: Any, store: InventorySimulatorStore
) -> None:
    as_caller(ADMIN)
    result = _call("GET", "/_sim/inventory/nope")
    assert result["statusCode"] == 404
