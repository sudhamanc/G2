"""Task 4.4 — the router: auth matrix over all 13 operations, route-confusion
probes and the cancellation matrix (design §15; threat-model T-1/T-2)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import BODY, DEFINITION, PROFILE, api_event
from galaxy_common.auth import Caller

from fulfillment_core.router import build_router, reset_api_key_cache

ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))
NON_ADMIN = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))

BASE = PROFILE.control_base
API_KEY = "test-api-key"
VENDOR_HEADERS = {"x-api-key": API_KEY}

# The 13 operations (method, path, auth regime) — the matrix covers ALL of
# them, not a sample (threat-model T-2 review checkpoint).
OPERATIONS: list[tuple[str, str, str]] = [
    ("POST", PROFILE.accept_path, "vendor"),
    ("GET", PROFILE.accept_path, "vendor"),
    ("GET", PROFILE.status_path.replace("{id}", "wo-x"), "vendor"),
    ("POST", PROFILE.cancel_path, "vendor"),
    ("GET", f"{BASE}/config", "control"),
    ("PUT", f"{BASE}/config", "control"),
    ("GET", f"{BASE}/scenarios", "control"),
    ("GET", f"{BASE}/workTypes", "control"),
    ("GET", f"{BASE}/workTypes/{DEFINITION.name}", "control"),
    ("POST", f"{BASE}/seed", "control"),
    ("POST", f"{BASE}/reset", "control"),
    ("GET", f"{BASE}/workRecords", "control"),
    ("GET", f"{BASE}/workRecords/wo-x", "control"),
]


@pytest.fixture
def router_env(store: Any, secrets: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The seeded store + the API-key secret + a caller-injection seam."""
    store.put_worktype(
        {
            "name": DEFINITION.name,
            "kind": DEFINITION.kind,
            "serviceCategory": DEFINITION.service_category,
            "statusProgression": list(DEFINITION.status_progression),
            "stepDurationsMs": list(DEFINITION.step_durations_ms),
            "description": DEFINITION.description,
        }
    )
    monkeypatch.setenv("SIM_API_KEY_SECRET_ARN", "galaxy/dev/cosmos-simulator/api-key")
    reset_api_key_cache()
    return build_router(PROFILE)


def _set_caller(monkeypatch: pytest.MonkeyPatch, caller: Caller | None) -> None:
    def fake_authenticate(event: Any, config: Any) -> Caller:
        if caller is None:
            # The real authenticate raises the TMF-shaped 401 for a missing
            # or invalid token.
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
        from galaxy_common.auth import _current_caller

        _current_caller.set(caller)
        return caller

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)


def _call(
    router: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    query: str = "",
) -> dict[str, Any]:
    event = api_event(method, path, headers=headers, body=body, query=query)
    response = router.handler(event, None)
    response["json"] = json.loads(response["body"]) if response["body"] else None
    return response


# -- the control auth matrix over all 9 control operations ----------------------


@pytest.mark.parametrize(
    "method,path,regime", [op for op in OPERATIONS if op[2] == "control"]
)
def test_control_no_token_401(
    router_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    regime: str,
) -> None:
    _set_caller(monkeypatch, None)
    response = _call(router_env, method, path, body={} if method == "PUT" else None)
    assert response["statusCode"] == 401
    assert response["json"]["reason"]  # TMF-shaped


@pytest.mark.parametrize(
    "method,path,regime", [op for op in OPERATIONS if op[2] == "control"]
)
def test_control_non_admin_403(
    router_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    regime: str,
) -> None:
    _set_caller(monkeypatch, NON_ADMIN)
    response = _call(router_env, method, path, body={} if method == "PUT" else None)
    assert response["statusCode"] == 403
    assert response["json"]["reason"]


@pytest.mark.parametrize(
    "method,path,regime", [op for op in OPERATIONS if op[2] == "control"]
)
def test_control_admin_authorized(
    router_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    regime: str,
) -> None:
    _set_caller(monkeypatch, ADMIN)
    body: Any = None
    if method == "PUT":
        body = {"scenario": "happy-path"}
    if method == "POST" and path.endswith("/reset"):
        body = {}
    if method == "POST" and path.endswith("/seed"):
        body = {}
    response = _call(router_env, method, path, body=body)
    assert response["statusCode"] in (200, 404), (
        f"{method} {path} -> {response['statusCode']}"
    )


def test_control_rejections_change_no_state(
    router_env: Any, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A non-admin reset/seed/config-PUT changes nothing.
    _set_caller(monkeypatch, NON_ADMIN)
    _call(router_env, "POST", f"{BASE}/reset", body={})
    _call(router_env, "PUT", f"{BASE}/config", body={"scenario": "timeout"})
    config = store.get_config()
    assert config is not None and config["scenario"] == "happy-path"
    assert store.scan_works() == []


# -- the vendor auth gate ---------------------------------------------------------


def test_vendor_missing_key_401_no_state(router_env: Any, store: Any) -> None:
    response = _call(router_env, "POST", PROFILE.accept_path, body=BODY)
    assert response["statusCode"] == 401
    assert response["json"]["error"]["code"] == "UNAUTHORIZED"
    assert store.scan_works() == []  # no record, no state


def test_vendor_wrong_key_401(router_env: Any, store: Any) -> None:
    response = _call(
        router_env,
        "POST",
        PROFILE.accept_path,
        headers={"x-api-key": "wrong"},
        body=BODY,
    )
    assert response["statusCode"] == 401
    assert store.scan_works() == []


def test_vendor_accept_201_with_key(router_env: Any, store: Any) -> None:
    response = _call(
        router_env,
        "POST",
        PROFILE.accept_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": "k-router-1"},
        body=BODY,
    )
    assert response["statusCode"] == 201
    assert response["json"]["workOrderId"].startswith("wo-")
    assert len(store.scan_works()) == 1


def test_vendor_status_unknown_404(router_env: Any) -> None:
    response = _call(
        router_env,
        "GET",
        PROFILE.status_path.replace("{id}", "wo-nope"),
        headers=VENDOR_HEADERS,
    )
    assert response["statusCode"] == 404
    assert response["json"]["error"]["code"] == "NOT_FOUND"


def test_vendor_malformed_body_vendor_400(router_env: Any) -> None:
    # TEST-NRM-2 (m-0808): the data surface answers a malformed body with the
    # vendor 400 shape, before the shared parse's TMF 400.
    event = api_event("POST", PROFILE.accept_path, headers=VENDOR_HEADERS)
    event["body"] = "{not json"
    response = router_env.handler(event, None)
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["error"]["code"] == "INVALID_REQUEST"


# -- route-confusion probes (T-2: the two surfaces are independent) ----------------


def test_vendor_path_never_reaches_a_control_handler(
    router_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A /v1/... request never falls through to the control gate: no token is
    # needed (the api-key is), and a control path under /v1 does not exist.
    _set_caller(monkeypatch, None)  # no caller — the vendor gate must still work
    response = _call(router_env, "GET", PROFILE.accept_path, headers=VENDOR_HEADERS)
    assert response["statusCode"] == 200


def test_control_path_never_reaches_the_vendor_gate(
    router_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A control request without an api-key but with an admin caller is
    # authorized (the gates are per-operation, not per-prefix).
    _set_caller(monkeypatch, ADMIN)
    response = _call(router_env, "GET", f"{BASE}/scenarios")
    assert response["statusCode"] == 200


@pytest.mark.parametrize(
    "path",
    [
        "/v1/workOrders/../_sim/cosmos/config",
        "/_sim/cosmos/config/..",
        "/v1//workOrders",
        "/_sim/cosmos//config",
        "/v1/workOrders/",
    ],
)
def test_normalization_probes_do_not_cross_surfaces(
    router_env: Any, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    # No probe reaches a handler of the other regime: an unauthenticated
    # probe either 404s (no route) or answers its own regime's gate.
    _set_caller(monkeypatch, None)
    response = _call(router_env, "GET", path)
    assert response["statusCode"] in (401, 404), f"{path} -> {response['statusCode']}"


def test_unknown_route_404(router_env: Any) -> None:
    response = _call(router_env, "GET", "/v1/nope")
    assert response["statusCode"] == 404


# -- the cancellation matrix (design §18 hook 7) ------------------------------------


def _accept(router_env: Any, key: str, site: str = "site-a") -> str:
    response = _call(
        router_env,
        "POST",
        PROFILE.accept_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": key},
        body={**BODY, "siteRef": site},
    )
    assert response["statusCode"] == 201
    return response["json"]["workOrderId"]


def test_cancel_in_flight_200_suppresses_callback(router_env: Any, store: Any) -> None:
    work_id = _accept(router_env, "k-cancel-1")
    response = _call(
        router_env,
        "POST",
        PROFILE.cancel_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": "k-cancel-1-op"},
        body={"workOrderId": work_id},
    )
    assert response["statusCode"] == 200
    assert response["json"]["status"] == "cancelled"
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "suppressed"


def test_cancel_completed_409_naming_state(
    router_env: Any, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_id = _accept(router_env, "k-cancel-2")
    work = store.get_work(work_id)
    assert work is not None
    terminal_at = int(work["outcomePlan"]["terminalAtMs"])
    # Drive the router's clock past the terminal transition: the work is
    # completed, and the cancel handler materializes first → 409 BEFORE any
    # write (the outcome does not change).
    monkeypatch.setattr(
        "fulfillment_core.router.epoch_ms_now", lambda: terminal_at + 1000
    )
    response = _call(
        router_env,
        "POST",
        PROFILE.cancel_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": "k-cancel-2-op"},
        body={"workOrderId": work_id},
    )
    assert response["statusCode"] == 409
    assert response["json"]["error"]["code"] == "STATE_CONFLICT"
    assert "completed" in response["json"]["error"]["reason"]
    after = store.get_work(work_id)
    assert after is not None and after.get("cancelledAt") is None  # outcome unchanged


def test_cancel_unknown_404(router_env: Any) -> None:
    response = _call(
        router_env,
        "POST",
        PROFILE.cancel_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": "k-cancel-3-op"},
        body={"workOrderId": "wo-nope"},
    )
    assert response["statusCode"] == 404


def test_cancel_missing_work_order_id_400(router_env: Any) -> None:
    response = _call(
        router_env,
        "POST",
        PROFILE.cancel_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": "k-cancel-4-op"},
        body={"reason": "no ref"},
    )
    assert response["statusCode"] == 400


def test_cancel_same_key_replay_returns_original(router_env: Any) -> None:
    work_id = _accept(router_env, "k-cancel-5")
    first = _call(
        router_env,
        "POST",
        PROFILE.cancel_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": "k-cancel-5-op"},
        body={"workOrderId": work_id},
    )
    assert first["statusCode"] == 200
    replay = _call(
        router_env,
        "POST",
        PROFILE.cancel_path,
        headers={**VENDOR_HEADERS, "Idempotency-Key": "k-cancel-5-op"},
        body={"workOrderId": work_id},
    )
    assert replay["statusCode"] == 200
    assert replay["json"] == first["json"]


def test_accept_records_the_same_correlation_id_it_echoes(router_env: Any) -> None:
    """TEST-FS-3: the ``correlationId`` recorded on the work is the **same**
    id echoed on the response header — including the invalid-inbound-value
    path (the factory substitutes one fresh id; the core reads it from the
    active correlation context instead of re-resolving a second one)."""
    # The valid path: echoed == recorded == the inbound value.
    response = _call(
        router_env,
        "POST",
        PROFILE.accept_path,
        headers={
            **VENDOR_HEADERS,
            "Idempotency-Key": "k-corr-valid",
            "X-Correlation-Id": "corr-3",
        },
        body=BODY,
    )
    assert response["statusCode"] == 201
    echoed = response["headers"]["x-correlation-id"]
    assert echoed == "corr-3"
    assert response["json"]["correlationId"] == "corr-3"
    # The invalid path: the hostile value is never echoed (TM-02) and the
    # recorded id IS the substituted (echoed) id — the same one.
    hostile = "corr\ninjected: true"
    response = _call(
        router_env,
        "POST",
        PROFILE.accept_path,
        headers={
            **VENDOR_HEADERS,
            "Idempotency-Key": "k-corr-hostile",
            "X-Correlation-Id": hostile,
        },
        body=BODY,
    )
    assert response["statusCode"] == 201
    echoed = response["headers"]["x-correlation-id"]
    assert echoed and "\n" not in echoed and echoed != hostile
    assert response["json"]["correlationId"] == echoed
