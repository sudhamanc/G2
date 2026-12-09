"""Unit tests for the simulator's apply path (task 7.1): the spec scenarios
"Duplicate update is applied once", "Distinct updates apply separately",
"Product activation is accepted and confirmed", "Termination updates the
inventory item", "Recorded update carries the order item reference", and the
four scripted scenarios.
"""

from __future__ import annotations

from typing import Any

import pytest

from inventory_simulator import apply
from inventory_simulator.store import InventorySimulatorStore


def _product_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "Product",
        "status": "active",
        "productSpecification": {"id": "spec-1", "version": "1"},
        "productOrderItem": [{"id": "1"}],
        "place": [{"id": "site-a", "role": "install"}],
        "productCharacteristic": [
            {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
        ],
    }
    body.update(overrides)
    return body


def _apply(
    store: InventorySimulatorStore,
    *,
    key: str = "key-1",
    body: dict[str, Any] | None = None,
    inventory_type: str = "product",
) -> apply.ApplyOutcome:
    return apply.apply_update(
        inventory_type,
        body if body is not None else _product_body(),
        idempotency_key=key,
        correlation_id="corr-1",
        sleep=lambda _seconds: None,  # no real sleeping in tests
        callback_sender=lambda _payload, _delay: None,
    )


def _set_scenario(store: InventorySimulatorStore, **fields: Any) -> None:
    store.put_config(fields)


# ==========================================================================
# Happy path (sync mode)
# ==========================================================================


def test_product_activation_is_accepted_and_confirmed(
    store: InventorySimulatorStore,
) -> None:
    outcome = _apply(store)
    assert outcome.status == 201
    item = outcome.body
    assert item["@type"] == "Product"
    assert item["status"] == "active"
    assert item["id"].startswith("inv-")
    # The item is retrievable by id (the polling target).
    fetched = store.get_item("product", item["id"])
    assert fetched is not None
    assert fetched["status"] == "active"
    # The order item reference is recorded.
    assert fetched["orderItemId"] == "1"
    assert fetched["orderId"] == "order-1"


def test_termination_updates_the_inventory_item(
    store: InventorySimulatorStore,
) -> None:
    first = _apply(store, key="key-1")
    assert first.body["status"] == "active"
    # The termination resolves the item by the order item reference and
    # updates it (same deterministic id).
    second = _apply(
        store,
        key="key-2",
        body=_product_body(status="terminated"),
    )
    assert second.status == 201
    assert second.body["id"] == first.body["id"]
    assert second.body["status"] == "terminated"
    fetched = store.get_item("product", first.body["id"])
    assert fetched is not None
    assert fetched["status"] == "terminated"


def test_recorded_update_carries_the_order_item_reference(
    store: InventorySimulatorStore,
) -> None:
    _apply(store)
    records, total = store.list_updates()
    assert total == 1
    record = records[0]
    assert record["orderItemId"] == "1"
    assert record["orderId"] == "order-1"
    assert record["state"] == "applied"
    assert record["requestPayload"]["productOrderItem"] == [{"id": "1"}]


# ==========================================================================
# Idempotency
# ==========================================================================


def test_duplicate_update_is_applied_once(
    store: InventorySimulatorStore,
) -> None:
    """The same key re-sent: the original result is returned and nothing is
    applied a second time."""
    first = _apply(store, key="key-1")
    items_after_first = len(store.list_items()[0])
    updates_after_first = store.list_updates()[1]

    second = _apply(store, key="key-1")
    assert second.status == first.status
    assert second.body == first.body
    # No second item, no second update record.
    assert len(store.list_items()[0]) == items_after_first
    assert store.list_updates()[1] == updates_after_first


def test_distinct_updates_apply_separately(
    store: InventorySimulatorStore,
) -> None:
    first = _apply(store, key="key-1")
    second = _apply(
        store,
        key="key-2",
        body=_product_body(productOrderItem=[{"id": "2"}]),
    )
    assert first.body["id"] != second.body["id"]
    assert store.list_updates()[1] == 2


# ==========================================================================
# The reject scenario
# ==========================================================================


def test_reject_scenario_returns_tmf_409(
    store: InventorySimulatorStore,
) -> None:
    _set_scenario(store, scenario="reject")
    outcome = _apply(store)
    assert outcome.status == 409
    assert outcome.body["reason"] == "StateConflict"
    assert apply.REJECT_MESSAGE in outcome.body["message"]
    # Nothing applied.
    assert store.list_items()[0] == []
    # The record shows the rejection.
    records, _ = store.list_updates()
    assert records[0]["state"] == "rejected"
    # A non-2xx result is NOT cached under the idempotency key: the rejected
    # update was never applied, so the "applied exactly once" guarantee does
    # not bind it (the operator-retry scenario re-attempts with the same key).
    assert store.get_idempotency_record("key-1") is None


def test_reject_409_not_cached_so_operator_retry_reprocesses(
    store: InventorySimulatorStore,
) -> None:
    """The operator-retry leg: a rejected update (409) is not cached, so a
    retry with the SAME idempotency key re-processes instead of replaying the
    cached 409. Once the underlying condition clears (scenario back to
    happy-path), the retry confirms — the update is applied exactly once."""
    _set_scenario(store, scenario="reject")
    first = _apply(store, key="key-1")
    assert first.status == 409
    assert store.get_idempotency_record("key-1") is None

    # The operator retries with the same key after the condition clears.
    _set_scenario(store, scenario="happy-path")
    retry = _apply(store, key="key-1")
    assert retry.status == 201
    # Applied exactly once: one item, and the retry's result is now cached.
    assert len(store.list_items()[0]) == 1
    assert store.get_idempotency_record("key-1") is not None


def test_success_2xx_is_cached_under_the_idempotency_key(
    store: InventorySimulatorStore,
) -> None:
    """A 2xx success IS cached: a duplicate with the same key returns the
    original result and applies nothing a second time (applied exactly once)."""
    first = _apply(store, key="key-1")
    assert first.status == 201
    record = store.get_idempotency_record("key-1")
    assert record is not None
    assert record["status"] == 201

    second = _apply(store, key="key-1")
    assert second.status == first.status
    assert second.body == first.body
    # No second item, no second update record.
    assert len(store.list_items()[0]) == 1


# ==========================================================================
# The timeout scenario
# ==========================================================================


def test_timeout_scenario_applies_and_withholds(
    store: InventorySimulatorStore,
) -> None:
    """The update IS applied (durably); the response is withheld past the
    read timeout; a same-key retry gets the original result."""
    _set_scenario(store, scenario="timeout")
    slept: list[float] = []
    outcome = apply.apply_update(
        "product",
        _product_body(),
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=slept.append,
        callback_sender=lambda _payload, _delay: None,
    )
    assert outcome.status == 201
    # The scenario slept past the read timeout.
    assert apply.TIMEOUT_SCENARIO_SLEEP_S in slept
    # The item was applied.
    item = store.get_item("product", outcome.body["id"])
    assert item is not None
    assert item["status"] == "active"
    # A same-key retry returns the original result immediately.
    retry = _apply(store, key="key-1")
    assert retry.status == 201
    assert retry.body == outcome.body


# ==========================================================================
# The late-confirm scenario
# ==========================================================================


def test_late_confirm_scenario_defers_application(
    store: InventorySimulatorStore,
) -> None:
    """Immediate 202; the item is applied + confirmed AFTER the delay (the
    contract: "applies + confirms after callbackDelayMs")."""
    _set_scenario(
        store,
        scenario="late-confirm",
        callbackDelayMs=5000,
        callbackUrl="https://hub.example/cb",
    )
    slept: list[float] = []
    callbacks: list[dict[str, Any]] = []
    outcome = apply.apply_update(
        "product",
        _product_body(),
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=slept.append,
        callback_sender=lambda payload, _delay: callbacks.append(payload),
    )
    assert outcome.status == 202
    assert outcome.body["status"] == "accepted"
    external_ref = outcome.body["externalRef"]
    # The delay was slept before the application.
    assert 5.0 in slept
    # The item was applied after the delay.
    item = store.get_item("product", external_ref)
    assert item is not None
    assert item["status"] == "active"
    # The signed callback fired.
    assert len(callbacks) == 1
    assert callbacks[0]["externalRef"] == external_ref
    assert callbacks[0]["result"]["status"] == "confirmed"
    # The update record moved to applied.
    records, _ = store.list_updates()
    assert records[0]["state"] == "applied"
    assert records[0]["confirmedAt"] is not None


def test_late_confirm_retry_during_delay_returns_original(
    store: InventorySimulatorStore,
) -> None:
    """A same-key retry during the delay returns the original 202 (the IDEM
    record is written before the sleep)."""
    _set_scenario(store, scenario="late-confirm", callbackDelayMs=5000)
    first = apply.apply_update(
        "product",
        _product_body(),
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=lambda _s: None,
        callback_sender=lambda _p, _d: None,
    )
    retry = _apply(store, key="key-1")
    assert retry.status == 202
    assert retry.body == first.body


# ==========================================================================
# Callback completion mode
# ==========================================================================


def test_callback_mode_returns_202_and_fires_callback(
    store: InventorySimulatorStore,
) -> None:
    _set_scenario(
        store, completionMode="callback", callbackUrl="https://hub.example/cb"
    )
    callbacks: list[dict[str, Any]] = []
    outcome = apply.apply_update(
        "product",
        _product_body(),
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=lambda _s: None,
        callback_sender=lambda payload, _delay: callbacks.append(payload),
    )
    assert outcome.status == 202
    assert outcome.body["status"] == "accepted"
    # The item is applied now; the callback announces it after the delay.
    item = store.get_item("product", outcome.body["externalRef"])
    assert item is not None
    assert len(callbacks) == 1


def test_callback_mode_without_url_confirms_in_response(
    store: InventorySimulatorStore,
) -> None:
    _set_scenario(store, completionMode="callback", callbackUrl=None)
    outcome = _apply(store)
    assert outcome.status == 202
    # No callback URL: the 202 carries the external ref; the item is applied.
    item = store.get_item("product", outcome.body["externalRef"])
    assert item is not None


# ==========================================================================
# Service and resource families
# ==========================================================================


def test_service_family(store: InventorySimulatorStore) -> None:
    outcome = _apply(
        store,
        inventory_type="service",
        body={
            "@type": "Service",
            "state": "active",
            "serviceSpecification": {"id": "sd-wan-cfs-1"},
            "serviceOrderItem": [{"id": "2"}],
            "place": [{"id": "site-b", "role": "install"}],
            "serviceCharacteristic": [
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
            ],
        },
    )
    assert outcome.status == 201
    assert outcome.body["@type"] == "Service"
    assert outcome.body["state"] == "active"


def test_resource_family(store: InventorySimulatorStore) -> None:
    outcome = _apply(
        store,
        inventory_type="resource",
        body={
            "@type": "Resource",
            "administrativeState": "unlocked",
            "operationalState": "enable",
            "usageState": "active",
            "resourceSpecification": {"id": "ont-1"},
            "resourceCharacteristic": [
                {"name": "galaxyOrderItemRef", "valueType": "string", "value": "3"},
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"},
            ],
            "place": {"id": "site-c", "role": "install"},
        },
    )
    assert outcome.status == 201
    assert outcome.body["@type"] == "Resource"
    assert outcome.body["usageState"] == "active"


# ==========================================================================
# Injected failure (the configured failure rate)
# ==========================================================================


def test_injected_failure_is_retryable_503(
    store: InventorySimulatorStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure-rate draw is a retryable 503 with no application — the
    platform retries with the same key."""
    _set_scenario(store, failureRate=1.0)
    outcome = _apply(store)
    assert outcome.status == 503
    assert store.list_items()[0] == []
    # No IDEM record: the retry re-processes.
    assert store.get_idempotency_record("key-1") is None
