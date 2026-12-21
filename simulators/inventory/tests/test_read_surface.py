"""Unit tests for the inventory simulator's installed-base read surface,
seeding and adoption keying (add-installed-base-read-and-adopt — tasks
6.1–6.3).

Covers: the filters (customer via the ``galaxyCustomerId`` characteristic or
a seeded ``customerId``, site, specification, state), paging/totals,
idempotent repeated reads, ``apiKeyAuth`` on every new route (the route-gate
test — TM-17), the injection-hygiene check, seeding (merge-by-id,
deterministic ids, reset semantics, the admin gate — TM-17), the three read
scenarios, the adoption-create keying + idempotency, adopted-entry
readability with the reference, and that a failed/rejected entry is never
held as adopted.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event

from inventory_simulator import router
from inventory_simulator.store import InventorySimulatorStore

PRODUCT_PATH = "/tmf-api/productInventory/v4/product"
SERVICE_PATH = "/tmf-api/serviceInventory/v4/service"
RESOURCE_PATH = "/tmf-api/resourceInventoryManagement/v4/resource"
SEED_PATH = "/_sim/inventory/seed"
SCENARIO_PATH = "/_sim/inventory/scenario"

API_KEY_HEADERS = {"X-Api-Key": "the-api-key"}


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_item(
    store: InventorySimulatorStore,
    inventory_type: str,
    item_id: str,
    *,
    customer_id: str,
    site_id: str | None = None,
    state: str = "active",
    spec_id: str = "spec-1",
) -> None:
    """Seed a held item directly (test setup)."""
    if inventory_type == "product":
        item = {
            "id": item_id,
            "@type": "Product",
            "status": state,
            "productSpecification": {"id": spec_id, "version": "1"},
            "productCharacteristic": [
                {
                    "name": "galaxyCustomerId",
                    "valueType": "string",
                    "value": customer_id,
                }
            ],
        }
        if site_id:
            item["place"] = [{"id": site_id, "role": "install"}]
    elif inventory_type == "service":
        item = {
            "id": item_id,
            "@type": "Service",
            "state": state,
            "serviceSpecification": {"id": spec_id, "version": "1"},
            "serviceCharacteristic": [
                {
                    "name": "galaxyCustomerId",
                    "valueType": "string",
                    "value": customer_id,
                }
            ],
        }
        if site_id:
            item["place"] = [{"id": site_id, "role": "install"}]
    else:
        item = {
            "id": item_id,
            "@type": "Resource",
            "usageState": state,
            "resourceSpecification": {"id": spec_id, "version": "1"},
            "resourceCharacteristic": [
                {
                    "name": "galaxyCustomerId",
                    "valueType": "string",
                    "value": customer_id,
                }
            ],
        }
        if site_id:
            item["place"] = {"id": site_id, "role": "install"}
    item["inventoryType"] = inventory_type
    item["customerId"] = customer_id
    item["createdAt"] = "2026-12-14T09:00:00Z"
    item["updatedAt"] = "2026-12-14T09:00:00Z"
    store.put_item(inventory_type, item)


# ==========================================================================
# Task 6.1 — the read endpoints
# ==========================================================================


def test_seeded_entries_are_returned_by_filter(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """Scenario "Seeded entries are returned by filter": the customer filter
    (the ``galaxyCustomerId`` characteristic), the site filter, the
    specification filter and the state filter all match."""
    _seed_item(store, "product", "inv-1", customer_id="cust-1", site_id="site-1")
    _seed_item(store, "product", "inv-2", customer_id="cust-2", site_id="site-2")
    result = router.handler(
        make_api_event(
            method="GET",
            path=PRODUCT_PATH,
            headers=API_KEY_HEADERS,
            query_string="customerId=cust-1",
        ),
        None,
    )
    assert result["statusCode"] == 200
    items = _body(result)
    assert [item["id"] for item in items] == ["inv-1"]
    # The site filter.
    result = router.handler(
        make_api_event(
            method="GET",
            path=PRODUCT_PATH,
            headers=API_KEY_HEADERS,
            query_string="siteId=site-2",
        ),
        None,
    )
    assert [item["id"] for item in _body(result)] == ["inv-2"]
    # The specification filter.
    result = router.handler(
        make_api_event(
            method="GET",
            path=PRODUCT_PATH,
            headers=API_KEY_HEADERS,
            query_string="specificationId=spec-1",
        ),
        None,
    )
    assert len(_body(result)) == 2
    # The state filter (product → ``status``).
    _seed_item(store, "product", "inv-3", customer_id="cust-1", state="terminated")
    result = router.handler(
        make_api_event(
            method="GET",
            path=PRODUCT_PATH,
            headers=API_KEY_HEADERS,
            query_string="state=active",
        ),
        None,
    )
    assert [item["id"] for item in _body(result)] == ["inv-1", "inv-2"]


def test_filters_combine_and_page_with_totals(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """The filters are combinable; ``offset``/``limit`` page the result and
    the totals headers are consistent with the query."""
    for index in range(5):
        _seed_item(
            store,
            "service",
            f"svc-{index}",
            customer_id="cust-1",
            site_id=f"site-{index}",
        )
    result = router.handler(
        make_api_event(
            method="GET",
            path=SERVICE_PATH,
            headers=API_KEY_HEADERS,
            query_string="customerId=cust-1&offset=0&limit=2",
        ),
        None,
    )
    assert result["statusCode"] == 200
    headers = {k.lower(): v for k, v in result["headers"].items()}
    assert headers["x-total-count"] == "5"
    assert headers["x-result-count"] == "2"
    assert len(_body(result)) == 2
    # The second page.
    result = router.handler(
        make_api_event(
            method="GET",
            path=SERVICE_PATH,
            headers=API_KEY_HEADERS,
            query_string="customerId=cust-1&offset=2&limit=2",
        ),
        None,
    )
    headers = {k.lower(): v for k, v in result["headers"].items()}
    assert headers["x-total-count"] == "5"
    assert headers["x-result-count"] == "2"


def test_repeated_reads_change_nothing(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """Scenario "Repeated reads change nothing": reads are side-effect-free
    and idempotent (repeated reads identical, state unchanged)."""
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    first = router.handler(
        make_api_event(method="GET", path=PRODUCT_PATH, headers=API_KEY_HEADERS), None
    )
    second = router.handler(
        make_api_event(method="GET", path=PRODUCT_PATH, headers=API_KEY_HEADERS), None
    )
    assert first["statusCode"] == second["statusCode"] == 200
    assert _body(first) == _body(second)
    # The held state is unchanged (one item, same id).
    items, total = store.read_items("product")
    assert total == 1
    assert items[0]["id"] == "inv-1"


def test_read_requires_api_key_on_every_new_route(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """TM-17 carry-forward (the route-gate test): ``apiKeyAuth`` on every new
    read route — a missing or wrong key is a TMF-shaped 401, no data."""
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    for path in (PRODUCT_PATH, SERVICE_PATH, RESOURCE_PATH):
        result = router.handler(make_api_event(method="GET", path=path), None)
        assert result["statusCode"] == 401, path
        assert _body(result)["code"] == "401"
        result = router.handler(
            make_api_event(method="GET", path=path, headers={"X-Api-Key": "wrong-key"}),
            None,
        )
        assert result["statusCode"] == 401, path


def test_filter_values_cannot_inject_into_key_construction(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """TM-17 injection hygiene: the filter values are matched in code — a
    hostile value matches nothing and never reaches the DynamoDB
    key/index construction (the read returns an empty page, not an error and
    not another customer's data)."""
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    result = router.handler(
        make_api_event(
            method="GET",
            path=PRODUCT_PATH,
            headers=API_KEY_HEADERS,
            query_string="customerId=cust-1'%20OR%20'1'='1",
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result) == []


def test_over_length_filter_is_400(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    result = router.handler(
        make_api_event(
            method="GET",
            path=PRODUCT_PATH,
            headers=API_KEY_HEADERS,
            query_string=f"customerId={'x' * 257}",
        ),
        None,
    )
    assert result["statusCode"] == 400


# ==========================================================================
# Task 6.2 — seeding
# ==========================================================================


def _seed_request(entries: list[dict[str, Any]]) -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=SEED_PATH,
        body={"entries": entries},
    )


def test_seeding_adds_entries_to_the_read_surface(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    result = router.handler(
        _seed_request(
            [
                {
                    "inventoryType": "service",
                    "customerId": "cust-1",
                    "siteId": "site-1",
                    "item": {
                        "@type": "Service",
                        "state": "active",
                        "serviceSpecification": {"id": "spec-1", "version": "1"},
                    },
                }
            ]
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["seeded"] == 1
    # The seeded entry joins the filterable collections immediately.
    read = router.handler(
        make_api_event(
            method="GET",
            path=SERVICE_PATH,
            headers=API_KEY_HEADERS,
            query_string="customerId=cust-1",
        ),
        None,
    )
    items = _body(read)
    assert len(items) == 1
    assert items[0]["customerId"] == "cust-1"
    assert items[0]["id"]  # a deterministic id was derived


def test_seeding_merge_by_id_and_deterministic_ids(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """Merge-by-id: an entry with an existing id replaces it; absent id → a
    deterministic id from ``(seed, inventoryType, customerId, siteId,
    position)`` (the same request replays the same estate)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    # An explicit id replaces an existing one.
    _seed_item(
        store, "service", "svc-seed-0001", customer_id="cust-1", state="terminated"
    )
    router.handler(
        _seed_request(
            [
                {
                    "inventoryType": "service",
                    "customerId": "cust-1",
                    "id": "svc-seed-0001",
                    "item": {"@type": "Service", "state": "active"},
                }
            ]
        ),
        None,
    )
    items, _total = store.read_items("service")
    assert len(items) == 1
    assert items[0]["state"] == "active"  # replaced
    # Deterministic ids: the same request twice → the same ids (merge).
    entry = {
        "inventoryType": "service",
        "customerId": "cust-2",
        "siteId": "site-7",
        "item": {"@type": "Service", "state": "active"},
    }
    router.handler(_seed_request([entry]), None)
    first_ids = sorted(item["id"] for item in store.read_items("service")[0])
    router.handler(_seed_request([entry]), None)
    second_ids = sorted(item["id"] for item in store.read_items("service")[0])
    assert first_ids == second_ids


def test_seed_response_carries_held_ids(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """TEST-IB-2: the seed 200 response carries ``{seeded, heldIds}`` (both
    contract-required) — ``heldIds`` is every held inventory item id after
    seeding (the seeded entry and the pre-existing ones)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-preexisting", customer_id="cust-0")
    result = router.handler(
        _seed_request(
            [
                {
                    "inventoryType": "service",
                    "customerId": "cust-1",
                    "siteId": "site-1",
                    "id": "svc-held-1",
                    "item": {"@type": "Service", "state": "active"},
                }
            ]
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["seeded"] == 1
    assert isinstance(body["heldIds"], list)
    # The seeded entry and the pre-existing one are both held.
    assert "svc-held-1" in body["heldIds"]
    assert "inv-preexisting" in body["heldIds"]


def test_seed_out_of_range_number_is_rejected_not_500(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """TEST-IB-1: a schema-valid item carrying a number outside DynamoDB's
    storable range is rejected with a 400 naming the offender — never a
    contained 500 from the store serialization."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    result = router.handler(
        _seed_request(
            [
                {
                    "inventoryType": "product",
                    "customerId": "cust-1",
                    "item": {"@type": "Product", "n": 1.0000000000000001e126},
                }
            ]
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["code"] == "400"
    # Nothing was stored (the rejection happens before any put).
    _items, total = store.read_items("product")
    assert total == 0


def test_seed_float_nested_in_list_is_stored(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """TEST-IB-1: a float nested in a list is converted like any other float
    (the store's ``_clean`` recurses into lists) — the entry is stored and
    reads back with the value intact."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    result = router.handler(
        _seed_request(
            [
                {
                    "inventoryType": "product",
                    "customerId": "cust-1",
                    "id": "svc-nested-1",
                    "item": {"@type": "Product", "weights": [1.5, 2.5, {"x": 0.25}]},
                }
            ]
        ),
        None,
    )
    assert result["statusCode"] == 200
    read = router.handler(
        make_api_event(
            method="GET",
            path=f"{PRODUCT_PATH}/svc-nested-1",
            headers=API_KEY_HEADERS,
        ),
        None,
    )
    assert read["statusCode"] == 200
    assert _body(read)["weights"] == [1.5, 2.5, {"x": 0.25}]


def test_seeding_requires_admin(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """TM-17 carry-forward: the admin gate on the seed control (401 without
    a token; 403 for a non-admin caller)."""
    as_caller(None)
    result = router.handler(_seed_request([]), None)
    assert result["statusCode"] == 403  # the admin gate fails closed
    from inventory_sim_testkit import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(_seed_request([]), None)
    assert result["statusCode"] == 403


def test_reset_clears_seeded_state(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """Reset clears seeded state (restoring the delivered default seed
    only)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    router.handler(make_api_event(method="POST", path="/_sim/inventory/reset"), None)
    _items, total = store.read_items("product")
    assert total == 0
    # The default config is restored.
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy-path"


# ==========================================================================
# Task 6.3 — read scenarios + adoption keying
# ==========================================================================


def test_reject_scenario_answers_409_on_reads(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """The ``reject`` scenario answers a TMF-shaped 409 on reads (nothing
    returned)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    router.handler(
        make_api_event(method="PUT", path=SCENARIO_PATH, body={"scenario": "reject"}),
        None,
    )
    result = router.handler(
        make_api_event(method="GET", path=PRODUCT_PATH, headers=API_KEY_HEADERS), None
    )
    assert result["statusCode"] == 409
    assert _body(result)["code"] == "409"


def test_timeout_scenario_does_not_respond_quickly(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``timeout`` scenario does not respond within the read timeout (the
    platform's 503 path); the sleep is injectable-proven by the scenario's
    own constant."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    router.handler(
        make_api_event(method="PUT", path=SCENARIO_PATH, body={"scenario": "timeout"}),
        None,
    )
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: slept.append(seconds))
    result = router.handler(
        make_api_event(method="GET", path=PRODUCT_PATH, headers=API_KEY_HEADERS), None
    )
    assert result["statusCode"] == 200  # the read itself is side-effect-free
    assert slept and slept[0] >= 30.0  # past the platform's read timeout


def test_timeout_scenario_governs_by_id_reads(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-2500 build pin: the ``timeout`` scenario governs the BY-ID read —
    the platform's installed-base read (the lifecycle intake path) is by id,
    so it must not respond within the read timeout either (spec › "Timeout
    scenario fails platform reads" is unscoped to collections)."""
    from inventory_sim_testkit import ADMIN

    from inventory_simulator.apply import TIMEOUT_SCENARIO_SLEEP_S

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    router.handler(
        make_api_event(method="PUT", path=SCENARIO_PATH, body={"scenario": "timeout"}),
        None,
    )
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: slept.append(seconds))
    result = router.handler(
        make_api_event(
            method="GET", path=f"{PRODUCT_PATH}/inv-1", headers=API_KEY_HEADERS
        ),
        None,
    )
    assert result["statusCode"] == 200  # the read itself is side-effect-free
    assert slept and slept[0] >= TIMEOUT_SCENARIO_SLEEP_S  # past the read timeout


def test_reject_scenario_answers_409_on_by_id_reads(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """m-2500 build pin: the ``reject`` scenario answers a TMF-shaped 409 on
    the BY-ID read too (the scenarios cover the whole read surface)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    router.handler(
        make_api_event(method="PUT", path=SCENARIO_PATH, body={"scenario": "reject"}),
        None,
    )
    result = router.handler(
        make_api_event(
            method="GET", path=f"{PRODUCT_PATH}/inv-1", headers=API_KEY_HEADERS
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["code"] == "409"


def test_late_confirm_serves_by_id_reads_normally(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """``late-confirm`` serves the BY-ID read normally (like the collection
    read — no new control surface)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    router.handler(
        make_api_event(
            method="PUT", path=SCENARIO_PATH, body={"scenario": "late-confirm"}
        ),
        None,
    )
    result = router.handler(
        make_api_event(
            method="GET", path=f"{PRODUCT_PATH}/inv-1", headers=API_KEY_HEADERS
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["id"] == "inv-1"


def test_late_confirm_serves_reads_normally(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """``late-confirm`` serves reads normally (no new control surface)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    _seed_item(store, "product", "inv-1", customer_id="cust-1")
    router.handler(
        make_api_event(
            method="PUT", path=SCENARIO_PATH, body={"scenario": "late-confirm"}
        ),
        None,
    )
    result = router.handler(
        make_api_event(method="GET", path=PRODUCT_PATH, headers=API_KEY_HEADERS), None
    )
    assert result["statusCode"] == 200
    assert len(_body(result)) == 1


def _adoption_body(
    inventory_type: str = "service",
    *,
    customer_id: str = "cust-2",
    batch_ref: str = "batch-1",
    spec_id: str = "spec-adopt-1",
) -> dict[str, Any]:
    char_key = {
        "product": "productCharacteristic",
        "service": "serviceCharacteristic",
        "resource": "resourceCharacteristic",
    }[inventory_type]
    body: dict[str, Any] = {
        char_key: [
            {"name": "galaxyCustomerId", "valueType": "string", "value": customer_id},
            {
                "name": "galaxyAdoptionBatchId",
                "valueType": "string",
                "value": batch_ref,
            },
        ],
    }
    if inventory_type == "product":
        body.update(
            {
                "@type": "Product",
                "status": "active",
                "productSpecification": {"id": spec_id, "version": "1"},
            }
        )
    elif inventory_type == "service":
        body.update(
            {
                "@type": "Service",
                "state": "active",
                "serviceSpecification": {"id": spec_id, "version": "1"},
            }
        )
    else:
        body.update(
            {
                "@type": "Resource",
                "administrativeState": "unlocked",
                "operationalState": "enable",
                "usageState": "active",
                "resourceSpecification": {"id": spec_id, "version": "1"},
            }
        )
    return body


def test_adoption_create_is_keyed_on_the_batch_tuple(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """The apply surface accepts adoption creates with the batch-reference
    keying tuple; the entry is held with its adoption reference and customer
    index."""
    result = router.handler(
        make_api_event(
            method="POST",
            path=SERVICE_PATH,
            headers={**API_KEY_HEADERS, "Idempotency-Key": "batch-1#e0"},
            body=_adoption_body("service"),
        ),
        None,
    )
    assert result["statusCode"] == 201
    item = _body(result)
    assert item["customerId"] == "cust-2"
    chars = {char["name"]: char["value"] for char in item["serviceCharacteristic"]}
    assert chars["galaxyAdoptionBatchId"] == "batch-1"
    # The adopted entry is readable with its adoption reference (the spec's
    # scenario "Adopted entry is returned by a filtered read").
    read = router.handler(
        make_api_event(
            method="GET",
            path=SERVICE_PATH,
            headers=API_KEY_HEADERS,
            query_string="customerId=cust-2",
        ),
        None,
    )
    items = _body(read)
    assert len(items) == 1
    assert items[0]["id"] == item["id"]


def test_adoption_create_duplicate_key_applies_nothing(
    store: InventorySimulatorStore, secrets: Any
) -> None:
    """The same idempotency semantics hold: a duplicate per-entry key applies
    nothing, returns the original result."""
    body = _adoption_body("service")
    first = router.handler(
        make_api_event(
            method="POST",
            path=SERVICE_PATH,
            headers={**API_KEY_HEADERS, "Idempotency-Key": "batch-1#e0"},
            body=body,
        ),
        None,
    )
    second = router.handler(
        make_api_event(
            method="POST",
            path=SERVICE_PATH,
            headers={**API_KEY_HEADERS, "Idempotency-Key": "batch-1#e0"},
            body=body,
        ),
        None,
    )
    assert first["statusCode"] == second["statusCode"] == 201
    # The duplicate returns the ORIGINAL result (the held item is identical;
    # the replayed body may omit null members — the id + state match).
    assert _body(first)["id"] == _body(second)["id"]
    assert _body(first)["state"] == _body(second)["state"]
    _items, total = store.read_items("service")
    assert total == 1  # applied exactly once


def test_rejected_adoption_is_never_held_as_adopted(
    store: InventorySimulatorStore,
    secrets: Any,
    as_caller: Any,
) -> None:
    """A failed/rejected entry is never held as adopted: the ``reject``
    scenario applies nothing (the entry is never held)."""
    from inventory_sim_testkit import ADMIN

    as_caller(ADMIN)
    router.handler(
        make_api_event(method="PUT", path=SCENARIO_PATH, body={"scenario": "reject"}),
        None,
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=SERVICE_PATH,
            headers={**API_KEY_HEADERS, "Idempotency-Key": "batch-1#e0"},
            body=_adoption_body("service"),
        ),
        None,
    )
    assert result["statusCode"] == 409
    _items, total = store.read_items("service")
    assert total == 0  # never held as adopted
