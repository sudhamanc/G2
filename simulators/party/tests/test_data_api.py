"""Unit tests for the party simulator data API (task 7.2).

The spec scenarios: "Seeded customer is resolvable by external id", "Rename is
reflected in subsequent lookups", "Created customer is retrievable", "Down
scenario makes reference lookups fail", "Stale-data scenario serves outdated
records", "Live scenario switch during a run".
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event

from party_simulator import deps, router, seed
from party_simulator.store import PartySimulatorStore


@pytest.fixture(autouse=True)
def seeded_store(store: PartySimulatorStore) -> PartySimulatorStore:
    deps.set_store(store)
    seed.seed_all(store)
    yield store
    deps.set_store(None)


def _event(method: str, path: str, query: str = "", body: Any = None) -> dict[str, Any]:
    return make_api_event(
        method=method,
        path=path,
        query_string=query,
        body=json.dumps(body) if body is not None else None,
    )


def _call(method: str, path: str, query: str = "", body: Any = None) -> dict[str, Any]:
    return router.handler(_event(method, path, query, body), None)


# --------------------------------------------------------------------------
# Seeded customer is resolvable by external id
# --------------------------------------------------------------------------


def test_seeded_customer_resolvable_by_external_id() -> None:
    response = _call("GET", "/customers", "externalId=customer-a")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 1
    customer = body[0]
    assert customer["externalId"] == "customer-a"
    assert customer["name"] == "Acme Enterprises"
    assert customer["id"]  # non-empty id


def test_seeded_customer_resolvable_by_id() -> None:
    response = _call("GET", "/customers/sim-cust-1")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["externalId"] == "customer-a"


def test_seeded_billing_account_and_party_role() -> None:
    response = _call("GET", "/billingAccounts", "externalId=ba-77")
    assert response["statusCode"] == 200
    assert json.loads(response["body"])[0]["name"] == "Acme Enterprises — Billing"
    response = _call("GET", "/partyRoles", "externalId=ext-party-3")
    assert response["statusCode"] == 200
    assert json.loads(response["body"])[0]["customerExternalId"] == "customer-a"


# --------------------------------------------------------------------------
# Rename is reflected in subsequent lookups
# --------------------------------------------------------------------------


def test_rename_reflected_in_subsequent_lookups() -> None:
    # Rename customer-a.
    response = _call("PUT", "/customers/sim-cust-1", body={"name": "Acme Renamed"})
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["name"] == "Acme Renamed"
    # The id and externalId are unchanged.
    body = json.loads(response["body"])
    assert body["id"] == "sim-cust-1"
    assert body["externalId"] == "customer-a"
    # Subsequent lookups return the new name.
    response = _call("GET", "/customers/sim-cust-1")
    assert json.loads(response["body"])["name"] == "Acme Renamed"
    response = _call("GET", "/customers", "externalId=customer-a")
    assert json.loads(response["body"])[0]["name"] == "Acme Renamed"


# --------------------------------------------------------------------------
# Created customer is retrievable
# --------------------------------------------------------------------------


def test_created_customer_retrievable() -> None:
    response = _call(
        "POST",
        "/customers",
        body={"externalId": "ext-new", "name": "New Corp"},
    )
    assert response["statusCode"] == 201
    created = json.loads(response["body"])
    assert created["id"]  # server-generated
    # Retrievable by id and by external identifier.
    response = _call("GET", f"/customers/{created['id']}")
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["externalId"] == "ext-new"
    response = _call("GET", "/customers", "externalId=ext-new")
    assert response["statusCode"] == 200
    assert len(json.loads(response["body"])) == 1


def test_create_duplicate_external_id_is_409() -> None:
    response = _call(
        "POST", "/customers", body={"externalId": "customer-a", "name": "Dup"}
    )
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["error"] == "conflict"


def test_create_missing_required_field_is_400() -> None:
    response = _call("POST", "/customers", body={"name": "No External Id"})
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["error"] == "invalid_request"


def test_create_unknown_key_is_400() -> None:
    response = _call(
        "POST", "/customers", body={"externalId": "x", "name": "X", "bogus": 1}
    )
    assert response["statusCode"] == 400


# --------------------------------------------------------------------------
# Down scenario makes reference lookups fail
# --------------------------------------------------------------------------


def test_down_scenario_makes_lookups_fail(store: PartySimulatorStore) -> None:
    store.put_config({"scenario": "down"})
    response = _call("GET", "/customers", "externalId=customer-a")
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["error"] == "service_unavailable"
    # No customer data is returned.
    assert "Acme" not in response["body"]


def test_down_scenario_rejects_writes(store: PartySimulatorStore) -> None:
    store.put_config({"scenario": "down"})
    response = _call("POST", "/customers", body={"externalId": "x", "name": "X"})
    assert response["statusCode"] == 503


# --------------------------------------------------------------------------
# Stale-data scenario serves outdated records
# --------------------------------------------------------------------------


def test_stale_data_serves_outdated_records(store: PartySimulatorStore) -> None:
    # Rename customer-a BEFORE selecting the scenario.
    _call("PUT", "/customers/sim-cust-1", body={"name": "Acme Renamed"})
    # Select stale-data.
    store.put_config({"scenario": "stale-data"})
    # The lookup returns the PRE-RENAME (seeded) record.
    response = _call("GET", "/customers/sim-cust-1")
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["name"] == "Acme Enterprises"
    # The live record still holds the rename (the seed is not mutated).
    live = store.get_record("customers", "sim-cust-1")
    assert live is not None
    assert live["name"] == "Acme Renamed"


# --------------------------------------------------------------------------
# Live scenario switch during a run
# --------------------------------------------------------------------------


def test_live_scenario_switch_during_a_run(store: PartySimulatorStore) -> None:
    # Serving on happy.
    response = _call("GET", "/customers", "externalId=customer-a")
    assert response["statusCode"] == 200
    # Switch to down mid-run (no redeployment).
    store.put_config({"scenario": "down"})
    # Subsequent lookups fail per the new scenario.
    response = _call("GET", "/customers", "externalId=customer-a")
    assert response["statusCode"] == 503
    # Switch back to happy → recovery.
    store.put_config({"scenario": "happy"})
    response = _call("GET", "/customers", "externalId=customer-a")
    assert response["statusCode"] == 200


# --------------------------------------------------------------------------
# Paging validation (SEC-PA-01 — vendor-style 400, never a 500)
# --------------------------------------------------------------------------


def test_paging_valid_values_page_the_records() -> None:
    response = _call("GET", "/customers", "offset=1&limit=1")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert len(body) == 1
    assert body[0]["externalId"] == "customer-b"
    # offset beyond the end → an empty page, not an error.
    response = _call("GET", "/customers", "offset=99")
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == []


@pytest.mark.parametrize(
    "query",
    [
        "offset=abc",
        "offset=-1",
        "limit=abc",
        "limit=-5",
        "offset=1.5",
        "limit=1e3",
    ],
)
def test_bad_paging_values_are_vendor_400_not_500(query: str) -> None:
    response = _call("GET", "/customers", query)
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["error"] == "invalid_request"
    assert "message" in body


def test_negative_paging_never_slices_from_the_end() -> None:
    # A negative limit/offset used to slice unexpectedly (truncate from the
    # end / count from the end); both are now rejected (SEC-PA-01).
    for query in ("limit=-1", "offset=-2"):
        response = _call("GET", "/customers", query)
        assert response["statusCode"] == 400


# --------------------------------------------------------------------------
# Unknown record / route
# --------------------------------------------------------------------------


def test_unknown_customer_id_is_404() -> None:
    response = _call("GET", "/customers/nope")
    assert response["statusCode"] == 404
    assert json.loads(response["body"])["error"] == "not_found"


def test_unknown_route_is_404() -> None:
    response = _call("GET", "/nope")
    assert response["statusCode"] == 404
