"""Unit tests for ``dispatch.py`` (task 3.2): the outbound TMF body for all
three families and both actions, asserting the exact published field names
and the ``galaxyOrderItemRef`` characteristic — and that the projection/event
state stays ``active``/``terminated`` regardless of the TMF-native fields.
"""

from __future__ import annotations

from typing import Any

from inventory_sync import dispatch

NOW_ISO = "2026-12-06T18:00:00+00:00"


def _update(**overrides: Any) -> dict[str, Any]:
    update: dict[str, Any] = {
        "id": "upd-1",
        "idempotency_key": "key-1",
        "inventory_type": "product",
        "action": "activate",
        "order_id": "order-1",
        "order_item_id": "1",
        "site_id": "site-a",
        "inventory_item_id": None,
        "state": "accepted",
        "attempts": 0,
        "assigned_system_id": "inventory-simulator",
        "payload": {
            "inventoryType": "product",
            "action": "activate",
            "orderId": "order-1",
            "orderItemId": "1",
            "siteId": "site-a",
            "inventory": {
                "@type": "ProductInventoryInput",
                "productSpecification": {"id": "spec-1", "version": "1"},
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "valueType": "integer", "value": 1000}
                ],
            },
        },
    }
    update.update(overrides)
    return update


# --------------------------------------------------------------------------
# TMF637 Product
# --------------------------------------------------------------------------


def test_product_activation_body() -> None:
    body = dispatch.build_product_body(_update(), now_iso=NOW_ISO)
    assert body["@type"] == "Product"
    assert body["status"] == "active"
    assert body["productSpecification"] == {"id": "spec-1", "version": "1"}
    assert body["productOrderItem"] == [{"id": "1"}]
    assert body["place"] == [{"id": "site-a", "role": "install"}]
    assert body["startDate"] == NOW_ISO
    assert "terminationDate" not in body
    assert body["productCharacteristic"][0]["name"] == "bandwidthMbps"
    # The stamped order reference (the Galaxy convention — the simulator's
    # records and item index key on it).
    assert {
        "name": "galaxyOrderId",
        "valueType": "string",
        "value": "order-1",
    } in body["productCharacteristic"]


def test_product_termination_body() -> None:
    body = dispatch.build_product_body(_update(action="terminate"), now_iso=NOW_ISO)
    assert body["status"] == "terminated"
    assert body["terminationDate"] == NOW_ISO
    assert "startDate" not in body


def test_product_body_without_site() -> None:
    body = dispatch.build_product_body(_update(site_id=None), now_iso=NOW_ISO)
    assert "place" not in body


def test_product_body_with_inventory_item_id() -> None:
    body = dispatch.build_product_body(
        _update(inventory_item_id="inv-1"), now_iso=NOW_ISO
    )
    assert body["id"] == "inv-1"


# --------------------------------------------------------------------------
# TMF638 Service
# --------------------------------------------------------------------------


def _service_update(**overrides: Any) -> dict[str, Any]:
    update = _update(
        inventory_type="service",
        order_item_id="2",
        site_id="site-b",
        payload={
            "inventoryType": "service",
            "action": "activate",
            "orderId": "order-1",
            "orderItemId": "2",
            "siteId": "site-b",
            "inventory": {
                "@type": "ServiceInventoryInput",
                "serviceSpecification": {"id": "sd-wan-cfs-1"},
                "serviceType": "sd-wan",
            },
        },
    )
    update.update(overrides)
    return update


def test_service_activation_body() -> None:
    body = dispatch.build_service_body(_service_update(), now_iso=NOW_ISO)
    assert body["@type"] == "Service"
    assert body["state"] == "active"
    assert body["serviceSpecification"] == {"id": "sd-wan-cfs-1"}
    assert body["serviceOrderItem"] == [{"id": "2"}]
    assert body["place"] == [{"id": "site-b", "role": "install"}]
    assert body["serviceType"] == "sd-wan"
    assert body["startDate"] == NOW_ISO


def test_service_termination_body() -> None:
    body = dispatch.build_service_body(
        _service_update(action="terminate"), now_iso=NOW_ISO
    )
    assert body["state"] == "terminated"
    assert body["endDate"] == NOW_ISO


# --------------------------------------------------------------------------
# TMF639 Resource (the published-field mapping)
# --------------------------------------------------------------------------


def _resource_update(**overrides: Any) -> dict[str, Any]:
    update = _update(
        inventory_type="resource",
        order_item_id="3",
        site_id="site-c",
        payload={
            "inventoryType": "resource",
            "action": "activate",
            "orderId": "order-1",
            "orderItemId": "3",
            "siteId": "site-c",
            "inventory": {
                "@type": "ResourceInventoryInput",
                "resourceSpecification": {"id": "ont-resource-1"},
            },
        },
    )
    update.update(overrides)
    return update


def test_resource_activation_body_maps_published_fields() -> None:
    body = dispatch.build_resource_body(_resource_update(), now_iso=NOW_ISO)
    assert body["@type"] == "Resource"
    # The published-field mapping (design §1/§3.4 — TMF639 v4 publishes no
    # active/terminated status vocabulary).
    assert body["administrativeState"] == "unlocked"
    assert body["operationalState"] == "enable"
    assert body["usageState"] == "active"
    assert body["startOperatingDate"] == NOW_ISO
    assert "endOperatingDate" not in body
    # The order item reference rides the galaxyOrderItemRef characteristic.
    assert {
        "name": "galaxyOrderItemRef",
        "valueType": "string",
        "value": "3",
    } in body["resourceCharacteristic"]
    # TMF639 v4 place is singular.
    assert body["place"] == {"id": "site-c", "role": "install"}


def test_resource_termination_body_maps_published_fields() -> None:
    body = dispatch.build_resource_body(
        _resource_update(action="terminate"), now_iso=NOW_ISO
    )
    assert body["administrativeState"] == "shutdown"
    assert body["operationalState"] == "disable"
    assert body["usageState"] == "idle"
    assert body["endOperatingDate"] == NOW_ISO
    assert "startOperatingDate" not in body


def test_resource_body_keeps_caller_characteristics() -> None:
    update = _resource_update()
    update["payload"]["inventory"]["resourceCharacteristic"] = [
        {"name": "ontModel", "valueType": "string", "value": "X1"}
    ]
    body = dispatch.build_resource_body(update, now_iso=NOW_ISO)
    names = [char["name"] for char in body["resourceCharacteristic"]]
    assert names == ["ontModel", "galaxyOrderItemRef", "galaxyOrderId"]


# --------------------------------------------------------------------------
# build_tmf_body dispatches by type
# --------------------------------------------------------------------------


def test_build_tmf_body_by_type() -> None:
    assert dispatch.build_tmf_body(_update(), now_iso=NOW_ISO)["@type"] == "Product"
    assert (
        dispatch.build_tmf_body(_service_update(), now_iso=NOW_ISO)["@type"]
        == "Service"
    )
    assert (
        dispatch.build_tmf_body(_resource_update(), now_iso=NOW_ISO)["@type"]
        == "Resource"
    )


# --------------------------------------------------------------------------
# dispatch_update stamps the idempotency key and the assigned system
# --------------------------------------------------------------------------


def test_dispatch_update_stamps_key_and_system(seam: Any) -> None:
    result = dispatch.dispatch_update(_update(), correlation_id="corr-1")
    invocation = seam.invocations[0]
    assert invocation["system_id"] == "inventory-simulator"
    assert invocation["idempotency_key"] == "key-1"
    assert invocation["operation"] == "applyInventoryUpdate"
    assert invocation["payload"]["@type"] == "Product"
    assert invocation["correlation_id"] == "corr-1"
    assert result.status == "accepted"


# --------------------------------------------------------------------------
# D2 ruling (board m-2474) — the apply operation is selected per type
# --------------------------------------------------------------------------


def test_dispatch_update_selects_operation_by_type(seam: Any) -> None:
    """Every type dispatches through its OWN registry operation (the
    simulator keys the inventory type off the URL — a service body on the
    product path 400s)."""
    dispatch.dispatch_update(_update(), correlation_id="corr-1")
    dispatch.dispatch_update(_service_update(), correlation_id="corr-1")
    dispatch.dispatch_update(_resource_update(), correlation_id="corr-1")
    operations = [inv["operation"] for inv in seam.invocations]
    assert operations == [
        "applyInventoryUpdate",
        "applyServiceInventoryUpdate",
        "applyResourceInventoryUpdate",
    ]
    # The bodies match the operations' types.
    assert seam.invocations[1]["payload"]["@type"] == "Service"
    assert seam.invocations[2]["payload"]["@type"] == "Resource"


def test_dispatch_update_unknown_type_is_permanent_config_error(seam: Any) -> None:
    """A type with no declared apply operation is a non-retryable
    configuration error — no hub call, permanent failure (the caller maps it
    to failed + fallout)."""
    result = dispatch.dispatch_update(
        _update(inventory_type="widget"), correlation_id="corr-1"
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is False
    assert result.error.code == "config-error"
    assert seam.invocations == []


# --------------------------------------------------------------------------
# apply_dispatch_result — the four outcome transitions
# --------------------------------------------------------------------------


def _confirm_result() -> Any:
    from inventory_sync.hub_adapter import ConnectorResult

    return ConnectorResult(
        status="completed",
        external_ref="inv-1",
        data={"confirmationId": "conf-1"},
        error=None,
    )


def test_completed_outcome_confirms_inline(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:

    from inventory_sync import repository

    update_id = repository.insert_update(
        db_conn,
        idempotency_key="key-1",
        inventory_type="product",
        action="activate",
        order_id="order-1",
        order_item_id="1",
        site_id="site-a",
        inventory_item_id=None,
        payload=_update()["payload"],
        assigned_system_id="inventory-simulator",
        confirm_by=None,
    )
    update = repository.load_update(db_conn, update_id)
    assert update is not None
    # The projection entry exists (created at submission).
    repository.upsert_projection_pending(
        db_conn,
        order_id="order-1",
        order_item_id="1",
        site_id="site-a",
        inventory_type="product",
        in_flight_update_id=update_id,
    )
    outcome = dispatch.apply_dispatch_result(
        update, _confirm_result(), correlation_id="c"
    )
    assert outcome == "confirmed"
    fresh = repository.load_update(db_conn, update_id)
    assert fresh is not None
    assert fresh["state"] == "confirmed"
    assert fresh["confirmation_id"] == "conf-1"
    # REV-IS-3: the inline sync-completed path persists the SoT reference —
    # the instruction can be polled/correlated by the SoT item id.
    assert fresh["external_ref"] == "inv-1"
    # Two outbox rows: the instruction state change + the type event.
    assert len(publisher.published) == 2
    types = {env["type"] for env in publisher.published}
    assert types == {
        "galaxy.inventory-sync.InventoryUpdateStateChangeEvent",
        "galaxy.inventory-sync.ProductStateChangeEvent",
    }
    # REV-IS-3 / design §8: the type event's id is the SoT's inventory item
    # id (the external reference) — never the projection entry id fallback.
    product_event = next(
        env
        for env in publisher.published
        if env["type"].endswith("ProductStateChangeEvent")
    )
    assert product_event["data"]["event"]["product"]["id"] == "inv-1"
    instruction_event = next(
        env
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    )
    assert instruction_event["data"]["event"]["inventoryUpdate"]["externalRef"] == (
        "inv-1"
    )


def test_accepted_outcome_marks_sent(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:

    from inventory_sync import repository

    update_id = repository.insert_update(
        db_conn,
        idempotency_key="key-1",
        inventory_type="product",
        action="activate",
        order_id="order-1",
        order_item_id="1",
        site_id="site-a",
        inventory_item_id=None,
        payload=_update()["payload"],
        assigned_system_id="inventory-simulator",
        confirm_by=None,
    )
    update = repository.load_update(db_conn, update_id)
    assert update is not None
    outcome = dispatch.apply_dispatch_result(
        update, seam.invoke_result or _accepted_result(), correlation_id="c"
    )
    assert outcome == "sent"
    fresh = repository.load_update(db_conn, update_id)
    assert fresh is not None
    assert fresh["state"] == "sent"
    assert fresh["external_ref"] == "inv-1"
    assert fresh["attempts"] == 1
    # REV-IS-2: the sent event reflects the COMMITTED row — the bumped
    # attempts and the external reference (the in-hand dict was the
    # pre-transition snapshot: attempts=0, no externalRef).
    sent_events = [
        env
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert len(sent_events) == 1
    body = sent_events[0]["data"]["event"]["inventoryUpdate"]
    assert body["state"] == "sent"
    assert body["attempts"] == 1
    assert body["externalRef"] == "inv-1"


def _accepted_result() -> Any:
    from inventory_sync.hub_adapter import ConnectorResult

    return ConnectorResult(
        status="accepted", external_ref="inv-1", data=None, error=None
    )


def test_failed_retryable_stays_accepted(
    db_conn: Any, provider: Any, seam: Any
) -> None:
    from inventory_sync import repository
    from inventory_sync.hub_adapter import ConnectorError, ConnectorResult

    update_id = repository.insert_update(
        db_conn,
        idempotency_key="key-1",
        inventory_type="product",
        action="activate",
        order_id="order-1",
        order_item_id="1",
        site_id="site-a",
        inventory_item_id=None,
        payload=_update()["payload"],
        assigned_system_id="inventory-simulator",
        confirm_by=None,
    )
    update = repository.load_update(db_conn, update_id)
    assert update is not None
    result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(retryable=True, code="read-timeout", message="timeout"),
    )
    outcome = dispatch.apply_dispatch_result(update, result, correlation_id="c")
    assert outcome == "accepted"  # stays — the sweeper re-dispatches
    fresh = repository.load_update(db_conn, update_id)
    assert fresh is not None
    assert fresh["state"] == "accepted"
    assert fresh["attempts"] == 1
    assert fresh["last_error"] == "timeout"


def test_failed_permanent_marks_failed_with_fallout(
    db_conn: Any, provider: Any, seam: Any, publisher: Any
) -> None:
    from inventory_sync import repository
    from inventory_sync.hub_adapter import ConnectorError, ConnectorResult

    update_id = repository.insert_update(
        db_conn,
        idempotency_key="key-1",
        inventory_type="product",
        action="activate",
        order_id="order-1",
        order_item_id="1",
        site_id="site-a",
        inventory_item_id=None,
        payload=_update()["payload"],
        assigned_system_id="inventory-simulator",
        confirm_by=None,
    )
    update = repository.load_update(db_conn, update_id)
    assert update is not None
    result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=False, code="http-409", message="rejected by the SoT"
        ),
    )
    outcome = dispatch.apply_dispatch_result(update, result, correlation_id="c")
    assert outcome == "failed"
    fresh = repository.load_update(db_conn, update_id)
    assert fresh is not None
    assert fresh["state"] == "failed"
    assert fresh["last_error"] == "rejected by the SoT"
    # The fallout item names the order item, the system and the reason.
    fallout_rows = db_conn.tables.get("inventory_fallout", [])
    assert len(fallout_rows) == 1
    assert fallout_rows[0]["order_item_id"] == "1"
    assert fallout_rows[0]["system_id"] == "inventory-simulator"
    assert fallout_rows[0]["reason"] == "rejected by the SoT"
    # The failure event carries the reason.
    assert len(publisher.published) == 1
    event = publisher.published[0]
    assert event["type"] == "galaxy.inventory-sync.InventoryUpdateStateChangeEvent"
    assert (
        event["data"]["event"]["inventoryUpdate"]["lastError"] == "rejected by the SoT"
    )
