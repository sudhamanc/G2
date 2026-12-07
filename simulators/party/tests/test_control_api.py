"""Unit tests for the party simulator control API (task 7.3).

The spec scenarios: "Invalid configuration is rejected" (150 failure rate /
negative latency → 400, previous kept), "Unauthenticated caller is rejected"
(401, no state change), "Caller without the admin role is forbidden" (403, no
state change), "Admin is authorized" (200, scenario changed).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.testing import make_api_event

from party_simulator import deps, router, seed
from party_simulator.store import PartySimulatorStore

ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
PM = Caller(kind="user", subject="user-pm", roles=("customerProjectManager",))


@pytest.fixture(autouse=True)
def seeded_store(store: PartySimulatorStore) -> PartySimulatorStore:
    deps.set_store(store)
    seed.seed_all(store)
    yield store
    deps.set_store(None)


@pytest.fixture
def as_caller(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Inject a verified caller, bypassing JWT (the auth wiring is proven in
    py-common; here we test the admin gate and the handlers)."""

    def _set(caller: Caller | None) -> None:
        def fake_authenticate(event: Any, config: Any) -> Caller | None:
            if caller is not None:
                auth_module._current_caller.set(caller)
            return caller

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    return _set


def _event(
    method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return make_api_event(
        method=method,
        path=path,
        headers=headers or {},
        body=json.dumps(body) if body is not None else None,
    )


def _call(method: str, path: str, body: Any = None) -> dict[str, Any]:
    return router.handler(_event(method, path, body), None)


# --------------------------------------------------------------------------
# Unauthenticated caller is rejected (401, no state change)
# --------------------------------------------------------------------------


def test_unauthenticated_caller_is_rejected(store: PartySimulatorStore) -> None:
    """No token → 401 TMF shape, no state change (the scenario is unchanged).

    The real ``authenticate`` runs (no monkeypatch) and raises MissingToken
    before any work.
    """
    response = router.handler(
        _event("PUT", "/_sim/party/config", {"scenario": "down"}), None
    )
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"]
    # The scenario is unchanged.
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy"


# --------------------------------------------------------------------------
# Caller without the admin role is forbidden (403, no state change)
# --------------------------------------------------------------------------


def test_caller_without_admin_role_is_forbidden(
    as_caller: Any, store: PartySimulatorStore
) -> None:
    as_caller(PM)
    response = _call("PUT", "/_sim/party/config", {"scenario": "down"})
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # The scenario is unchanged.
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy"


def test_non_admin_cannot_reset(as_caller: Any, store: PartySimulatorStore) -> None:
    as_caller(PM)
    response = _call("POST", "/_sim/party/reset")
    assert response["statusCode"] == 403


# --------------------------------------------------------------------------
# Admin is authorized (200, scenario changed)
# --------------------------------------------------------------------------


def test_admin_is_authorized(as_caller: Any, store: PartySimulatorStore) -> None:
    as_caller(ADMIN)
    response = _call("PUT", "/_sim/party/config", {"scenario": "down"})
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["scenario"] == "down"
    # The scenario is changed.
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "down"


def test_admin_can_get_config(as_caller: Any) -> None:
    as_caller(ADMIN)
    response = _call("GET", "/_sim/party/config")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["scenario"] == "happy"


def test_admin_lists_scenarios(as_caller: Any) -> None:
    as_caller(ADMIN)
    response = _call("GET", "/_sim/party/scenarios")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert {item["name"] for item in body} == {"happy", "stale-data", "down"}


# --------------------------------------------------------------------------
# Invalid configuration is rejected (400, previous kept)
# --------------------------------------------------------------------------


def test_failure_rate_out_of_range_is_400_previous_kept(
    as_caller: Any, store: PartySimulatorStore
) -> None:
    as_caller(ADMIN)
    # Set a known previous config first.
    _call("PUT", "/_sim/party/config", {"scenario": "happy", "failureRate": 10})
    # An out-of-range failure rate is rejected.
    response = _call("PUT", "/_sim/party/config", {"failureRate": 150})
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "InvalidInput"
    assert "failureRate" in body["message"]
    # The previous configuration remains in effect.
    config = store.get_config()
    assert config is not None
    assert config["failureRate"] == 10


def test_negative_latency_is_400_previous_kept(
    as_caller: Any, store: PartySimulatorStore
) -> None:
    as_caller(ADMIN)
    _call("PUT", "/_sim/party/config", {"latencyMs": 100})
    response = _call("PUT", "/_sim/party/config", {"latencyMs": -5})
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "InvalidInput"
    assert "latencyMs" in body["message"]
    config = store.get_config()
    assert config is not None
    assert config["latencyMs"] == 100


def test_unknown_scenario_is_400(as_caller: Any) -> None:
    as_caller(ADMIN)
    response = _call("PUT", "/_sim/party/config", {"scenario": "turbo"})
    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert body["reason"] == "InvalidInput"
    assert "scenario" in body["message"]


def test_unknown_config_key_is_400(as_caller: Any) -> None:
    as_caller(ADMIN)
    response = _call("PUT", "/_sim/party/config", {"bogus": True})
    assert response["statusCode"] == 400


# --------------------------------------------------------------------------
# Seed and reset
# --------------------------------------------------------------------------


def test_admin_seed_is_idempotent(as_caller: Any, store: PartySimulatorStore) -> None:
    as_caller(ADMIN)
    before = store.count_records()
    response = _call("POST", "/_sim/party/seed")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["customersSeeded"] == 2
    # Seeding does not duplicate records.
    assert store.count_records() == before


def test_admin_reset_restores_seeded_state(
    as_caller: Any, store: PartySimulatorStore
) -> None:
    as_caller(ADMIN)
    # Mutate: rename + add a record + change the scenario.
    _call("PUT", "/customers/sim-cust-1", body={"name": "Renamed"})
    store.put_config({"scenario": "down"})
    # Reset.
    response = _call("POST", "/_sim/party/reset")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["configRestored"] is True
    # The scenario is back to happy and the rename is gone.
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy"
    record = store.get_record("customers", "sim-cust-1")
    assert record is not None
    assert record["name"] == "Acme Enterprises"
