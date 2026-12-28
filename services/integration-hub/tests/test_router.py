"""Router dispatch + per-route auth tests (task 4.1, design §3.1/§9; F-01).

Dispatch of every contract route, the TMF-shaped 401 with no state change,
403 for a caller without the action, 503 when VP is unavailable, and — the
F-01 hook — a ``customerProjectManager`` token gets 403 on management
**reads** too.
"""

from __future__ import annotations

from typing import Any

import pytest
from galaxy_common import TmfApiError, TmfErrorKind, TmfRequest
from galaxy_common.auth import Caller, use_caller

from integration_hub import router
from tests.conftest import seed_system

BASE = "/tmf-api/integrationHubManagement/v5"


# --------------------------------------------------------------------------
# Dispatch (every contract route + the seam + the receiver)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", f"{BASE}/integrationSystem", router.registry_list_handler),
        ("POST", f"{BASE}/integrationSystem", router.registry_create_handler),
        ("GET", f"{BASE}/integrationSystem/cosmos", router.registry_item_handler),
        ("PATCH", f"{BASE}/integrationSystem/cosmos", router.registry_item_handler),
        ("DELETE", f"{BASE}/integrationSystem/cosmos", router.registry_item_handler),
        (
            "GET",
            f"{BASE}/integrationSystem/cosmos/versions",
            router.registry_versions_handler,
        ),
        ("GET", f"{BASE}/mapping", router.mapping_list_handler),
        ("POST", f"{BASE}/mapping", router.mapping_create_handler),
        ("GET", f"{BASE}/mapping/map-1", router.mapping_get_handler),
        ("POST", f"{BASE}/mapping/map-1/versions", router.mapping_version_handler),
        ("POST", f"{BASE}/mapping/map-1/activate", router.mapping_activate_handler),
        ("POST", f"{BASE}/mapping/map-1/retire", router.mapping_retire_handler),
        ("GET", f"{BASE}/openApiDescription", router.openapi_list_handler),
        ("POST", f"{BASE}/openApiDescription", router.openapi_create_handler),
        ("GET", f"{BASE}/openApiDescription/abc", router.openapi_get_handler),
        ("GET", f"{BASE}/openApiDescription/abc/content", router.content_handler),
        ("POST", f"{BASE}/testCall", router.test_call_handler),
        ("POST", "/invoke", router.invoke_handler),
        ("POST", "/poll", router.poll_handler),
        ("POST", "/callbacks/cosmos", router.callback_handler),
        # add-capability-registry (task 2.3): the capability-routing routes.
        ("GET", f"{BASE}/capability", router.capability_list_handler),
        ("POST", f"{BASE}/capability", router.capability_create_handler),
        ("GET", f"{BASE}/capability/cap-1", router.capability_item_handler),
        ("GET", f"{BASE}/capabilityAdapter", router.capability_adapter_list_handler),
        (
            "POST",
            f"{BASE}/capabilityAdapter",
            router.capability_adapter_create_handler,
        ),
        (
            "GET",
            f"{BASE}/capabilityAdapter/ca-1",
            router.capability_adapter_item_handler,
        ),
        ("GET", f"{BASE}/capabilityRoute", router.capability_route_list_handler),
        (
            "POST",
            f"{BASE}/capabilityRoute",
            router.capability_route_create_handler,
        ),
        (
            "GET",
            f"{BASE}/capabilityRoute/route-1",
            router.capability_route_item_handler,
        ),
        (
            "PATCH",
            f"{BASE}/capabilityRoute/route-1",
            router.capability_route_item_handler,
        ),
        (
            "GET",
            f"{BASE}/capabilityRoute/route-1/versions",
            router.capability_route_versions_handler,
        ),
        (
            "GET",
            f"{BASE}/capabilityResolution",
            router.capability_resolution_handler,
        ),
    ],
)
def test_dispatch_of_every_route(method: str, path: str, expected: Any) -> None:
    assert router._match_handler(path, method) is expected


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/invoke"),  # wrong method
        ("POST", "/poll/extra"),  # wrong shape
        ("GET", f"{BASE}/integrationSystem/cosmos/versions/extra"),
        ("PUT", f"{BASE}/mapping"),  # no such operation
        ("GET", "/tmf-api/otherManagement/v5/thing"),  # unknown family
        ("GET", "/"),
        # V-1 negative matrix: no DELETE/PATCH on capability or adapter; no
        # unmapped method or shape on the routing routes.
        ("DELETE", f"{BASE}/capability"),
        ("PATCH", f"{BASE}/capability"),
        ("PUT", f"{BASE}/capability"),
        ("DELETE", f"{BASE}/capability/cap-1"),
        ("PATCH", f"{BASE}/capability/cap-1"),
        ("POST", f"{BASE}/capability/cap-1"),
        ("DELETE", f"{BASE}/capabilityAdapter"),
        ("PATCH", f"{BASE}/capabilityAdapter"),
        ("DELETE", f"{BASE}/capabilityAdapter/ca-1"),
        ("PATCH", f"{BASE}/capabilityAdapter/ca-1"),
        ("DELETE", f"{BASE}/capabilityRoute"),
        ("DELETE", f"{BASE}/capabilityRoute/route-1"),
        ("PUT", f"{BASE}/capabilityRoute/route-1"),
        ("POST", f"{BASE}/capabilityRoute/route-1"),
        ("POST", f"{BASE}/capabilityRoute/route-1/versions"),
        ("DELETE", f"{BASE}/capabilityRoute/route-1/versions"),
        ("POST", f"{BASE}/capabilityResolution"),
        ("GET", f"{BASE}/capabilityResolution/extra"),
    ],
)
def test_unknown_routes_get_a_tmf_404(method: str, path: str) -> None:
    assert router._match_handler(path, method) is None
    response = router.handler(
        {"requestContext": {"http": {"method": method, "path": path}}, "headers": {}},
        None,
    )
    assert response["statusCode"] == 404
    body = __import__("json").loads(response["body"])
    assert body["code"] and body["reason"]  # TMF-shaped, non-empty


# --------------------------------------------------------------------------
# Authentication (401 TMF shape, no state change)
# --------------------------------------------------------------------------


def _event(
    method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    import json

    return {
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": headers or {},
        "body": json.dumps(body) if body is not None else None,
    }


def test_unauthenticated_management_is_rejected(hub_env: dict[str, Any]) -> None:
    """Spec: no valid token → 401 TMF-shaped; no entry created or changed."""
    db = hub_env["db"]
    response = router.handler(
        _event("POST", f"{BASE}/integrationSystem", body={"id": "x"}), None
    )
    assert response["statusCode"] == 401
    import json

    body = json.loads(response["body"])
    assert body["code"] and body["reason"]
    assert not db.tables["hub_system"]  # no state change


def test_unauthenticated_seam_is_rejected(hub_env: dict[str, Any]) -> None:
    response = router.handler(_event("POST", "/invoke", body={}), None)
    assert response["statusCode"] == 401


# --------------------------------------------------------------------------
# Authorization (Cedar, fail closed — F-01)
# --------------------------------------------------------------------------


def _request(method: str, path: str, body: Any = None) -> TmfRequest:
    import json

    return TmfRequest(
        method=method,
        path=path,
        headers={},
        query={},
        json=body,
        raw_body=json.dumps(body) if body is not None else None,
    )


def test_caller_without_the_action_is_forbidden(hub_env: dict[str, Any]) -> None:
    """Spec: an authenticated user without the integration-engineer role is
    forbidden (Cedar deny → 403), the entry unchanged."""
    db = hub_env["db"]
    hub_env["vp"].decision = "EXPLICIT_DENY"
    pm = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
    with (
        use_caller(pm),
        pytest.raises(TmfApiError) as excinfo,
    ):
        router._registry_create(
            _request("POST", f"{BASE}/integrationSystem", body={"id": "x"})
        )
    assert excinfo.value.kind == TmfErrorKind.AUTHORIZATION
    assert not db.tables["hub_system"]


def test_customer_project_manager_is_forbidden_on_reads_too(
    hub_env: dict[str, Any],
) -> None:
    """F-01: the read actions are NOT granted to customerProjectManager — a
    PM token gets 403 on management reads (registry, versions, mappings)."""
    seed_system(hub_env["db"])
    hub_env["vp"].decision = "EXPLICIT_DENY"  # the seeded grants deny the PM
    pm = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
    with use_caller(pm):
        for action in (
            lambda: router._registry_list(_request("GET", f"{BASE}/integrationSystem")),
            lambda: router._registry_item(
                _request("GET", f"{BASE}/integrationSystem/cosmos"), "cosmos"
            ),
            lambda: router._registry_versions(
                _request("GET", f"{BASE}/integrationSystem/cosmos/versions"), "cosmos"
            ),
            lambda: router._mapping_list(_request("GET", f"{BASE}/mapping")),
        ):
            with pytest.raises(TmfApiError) as excinfo:
                action()
            assert excinfo.value.kind == TmfErrorKind.AUTHORIZATION


def test_vp_unavailable_fails_closed_503(hub_env: dict[str, Any]) -> None:
    """VP error → 503 PolicyServiceUnavailable (fail closed), audited."""
    hub_env["vp"].decision = "UNAVAILABLE"
    engineer = Caller(kind="user", subject="eng-1", roles=("integrationEngineer",))
    with use_caller(engineer), pytest.raises(TmfApiError) as excinfo:
        router._registry_list(_request("GET", f"{BASE}/integrationSystem"))
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "PolicyServiceUnavailable"


def test_engineer_with_allow_passes(hub_env: dict[str, Any]) -> None:
    """The integrationEngineer (Cedar allow) reaches the service."""
    hub_env["vp"].decision = "ALLOW"
    engineer = Caller(kind="user", subject="eng-1", roles=("integrationEngineer",))
    with use_caller(engineer):
        response = router._registry_list(_request("GET", f"{BASE}/integrationSystem"))
    assert response.status == 200


# --------------------------------------------------------------------------
# IH-03/04/05: query-filter validation against the contract enums / bounds
# --------------------------------------------------------------------------


def _query_request(path: str, query: dict[str, str]) -> TmfRequest:
    return TmfRequest(
        method="GET", path=path, headers={}, query=query, json=None, raw_body=None
    )


@pytest.mark.parametrize(
    ("handler_name", "path", "query"),
    [
        ("_registry_list", f"{BASE}/integrationSystem", {"kind": "telepathy"}),
        ("_registry_list", f"{BASE}/integrationSystem", {"mode": "quantum"}),
        ("_registry_list", f"{BASE}/integrationSystem", {"kind": ""}),
        ("_mapping_list", f"{BASE}/mapping", {"status": "nope"}),
        ("_mapping_list", f"{BASE}/mapping", {"direction": "sideways"}),
    ],
)
def test_out_of_enum_filter_is_400(
    hub_env: dict[str, Any], handler_name: str, path: str, query: dict[str, str]
) -> None:
    """IH-03: an out-of-contract enum filter is a 400, not a silent 200."""
    hub_env["vp"].decision = "ALLOW"
    engineer = Caller(kind="user", subject="eng-1", roles=("integrationEngineer",))
    with use_caller(engineer), pytest.raises(TmfApiError) as excinfo:
        getattr(router, handler_name)(_query_request(path, query))
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"


@pytest.mark.parametrize(
    ("handler_name", "path", "query"),
    [
        ("_registry_list", f"{BASE}/integrationSystem", {"limit": "1001"}),
        ("_mapping_list", f"{BASE}/mapping", {"limit": "1001"}),
        ("_registry_list", f"{BASE}/integrationSystem", {"limit": "0"}),
    ],
)
def test_limit_out_of_bounds_is_400(
    hub_env: dict[str, Any], handler_name: str, path: str, query: dict[str, str]
) -> None:
    """IH-04: ``limit`` above the contract maximum (1000) or below the minimum
    is a 400."""
    hub_env["vp"].decision = "ALLOW"
    engineer = Caller(kind="user", subject="eng-1", roles=("integrationEngineer",))
    with use_caller(engineer), pytest.raises(TmfApiError) as excinfo:
        getattr(router, handler_name)(_query_request(path, query))
    assert excinfo.value.kind is TmfErrorKind.VALIDATION


@pytest.mark.parametrize(
    ("query",),
    [
        ({"systemId": ""},),
        ({"id": ""},),
    ],
)
def test_empty_min_length_filter_is_400(
    hub_env: dict[str, Any], query: dict[str, str]
) -> None:
    """IH-05: an empty ``systemId``/``id`` filter (contract minLength 1) is a
    400."""
    hub_env["vp"].decision = "ALLOW"
    engineer = Caller(kind="user", subject="eng-1", roles=("integrationEngineer",))
    with use_caller(engineer), pytest.raises(TmfApiError) as excinfo:
        router._mapping_list(_query_request(f"{BASE}/mapping", query))
    assert excinfo.value.kind is TmfErrorKind.VALIDATION


def test_in_contract_filters_pass(hub_env: dict[str, Any]) -> None:
    """In-contract filter values reach the service unchanged (200)."""
    hub_env["vp"].decision = "ALLOW"
    engineer = Caller(kind="user", subject="eng-1", roles=("integrationEngineer",))
    with use_caller(engineer):
        systems = router._registry_list(
            _query_request(
                f"{BASE}/integrationSystem",
                {"kind": "fulfillment", "mode": "simulator", "limit": "1000"},
            )
        )
        mappings = router._mapping_list(
            _query_request(
                f"{BASE}/mapping",
                {"status": "active", "direction": "request", "systemId": "cosmos"},
            )
        )
    assert systems.status == 200
    assert mappings.status == 200


# --------------------------------------------------------------------------
# add-capability-registry (task 2.3): Cedar gates + F-2 on the new handlers
# --------------------------------------------------------------------------


def test_capability_routing_handlers_deny_a_customer_project_manager(
    hub_env: dict[str, Any],
) -> None:
    """A CPM holds none of the capability-routing actions → 403 on every new
    handler (authorization runs before any body/query validation or load)."""
    hub_env["vp"].decision = "EXPLICIT_DENY"
    pm = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
    actions = [
        lambda: router._capability_list(_query_request(f"{BASE}/capability", {})),
        lambda: router._capability_create(
            _request("POST", f"{BASE}/capability", body={})
        ),
        lambda: router._capability_item(
            _request("GET", f"{BASE}/capability/cap-1"), "cap-1"
        ),
        lambda: router._capability_adapter_list(
            _query_request(f"{BASE}/capabilityAdapter", {})
        ),
        lambda: router._capability_adapter_create(
            _request("POST", f"{BASE}/capabilityAdapter", body={})
        ),
        lambda: router._capability_adapter_item(
            _request("GET", f"{BASE}/capabilityAdapter/ca-1"), "ca-1"
        ),
        lambda: router._capability_route_list(
            _query_request(f"{BASE}/capabilityRoute", {})
        ),
        lambda: router._capability_route_create(
            _request("POST", f"{BASE}/capabilityRoute", body={})
        ),
        lambda: router._capability_route_item(
            _request("GET", f"{BASE}/capabilityRoute/route-1"), "route-1"
        ),
        lambda: router._capability_route_item(
            _request("PATCH", f"{BASE}/capabilityRoute/route-1", body={"p": 1}),
            "route-1",
        ),
        lambda: router._capability_route_versions(
            _query_request(f"{BASE}/capabilityRoute/route-1/versions", {}),
            "route-1",
        ),
        lambda: router._capability_resolution(
            _query_request(
                f"{BASE}/capabilityResolution", {"capability": "activateService"}
            )
        ),
    ]
    with use_caller(pm):
        for action in actions:
            with pytest.raises(TmfApiError) as excinfo:
                action()
            assert excinfo.value.kind == TmfErrorKind.AUTHORIZATION
    assert hub_env["vp"].calls  # every handler gated by one Cedar decision


def test_resolution_authorizes_with_no_caller_supplied_resource_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-2: the resolution handler authorizes first with no caller-supplied
    resource id (the query is validated only after the allow)."""
    calls: list[tuple[str, str, str | None]] = []

    def fake_authorize(
        action: str, resource: str, resource_id: str | None = None
    ) -> None:
        calls.append((action, resource, resource_id))

    monkeypatch.setattr(router, "_authorize", fake_authorize)
    request = _query_request(f"{BASE}/capabilityResolution", {"capability": "x" * 400})
    with pytest.raises(TmfApiError) as excinfo:
        router._capability_resolution(request)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert calls == [("resolveCapability", "Capability", None)]


def test_resolution_denied_audit_target_never_echoes_the_query_value(
    hub_env: dict[str, Any],
) -> None:
    """F-2: a crafted capability query value is not written to the deny audit
    target (oracle: the audit target is the resource name only)."""
    hub_env["vp"].decision = "EXPLICIT_DENY"
    pm = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
    crafted = "x" * 400 + "; drop table hub_capability"
    with use_caller(pm), pytest.raises(TmfApiError) as excinfo:
        router._capability_resolution(
            _query_request(f"{BASE}/capabilityResolution", {"capability": crafted})
        )
    assert excinfo.value.kind == TmfErrorKind.AUTHORIZATION
    rows = list(hub_env["db"].tables["identity_audit_entry"].values())
    assert rows
    assert rows[0]["target"] == "Capability"
    assert crafted not in rows[0]["target"]
    assert len(rows[0]["target"]) <= 64


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE}/capability"),
        ("POST", f"{BASE}/capability"),
        ("GET", f"{BASE}/capability/1a2b3c4d-0000-4000-8000-000000000001"),
        ("GET", f"{BASE}/capabilityAdapter"),
        ("POST", f"{BASE}/capabilityAdapter"),
        ("GET", f"{BASE}/capabilityAdapter/2b3c4d5e-0000-4000-8000-000000000002"),
        ("GET", f"{BASE}/capabilityRoute"),
        ("POST", f"{BASE}/capabilityRoute"),
        ("GET", f"{BASE}/capabilityRoute/3c4d5e6f-0000-4000-8000-000000000003"),
        ("PATCH", f"{BASE}/capabilityRoute/3c4d5e6f-0000-4000-8000-000000000003"),
        (
            "GET",
            f"{BASE}/capabilityRoute/3c4d5e6f-0000-4000-8000-000000000003/versions",
        ),
        ("GET", f"{BASE}/capabilityResolution"),
    ],
)
def test_new_capability_routing_routes_reject_a_missing_token(
    method: str, path: str
) -> None:
    """Handler-side auth required-by-default (real authenticator): no token →
    401 TMF-shaped on every new route (no fake auth installed)."""
    response = router.handler(
        _event(method, path, body={} if method != "GET" else None),
        None,
    )
    assert response["statusCode"] == 401
    body = __import__("json").loads(response["body"])
    assert body["code"] and body["reason"]
