"""Contract tests: the integration-hub capability-routing API vs
``contracts/openapi/integration-hub.yaml`` 1.3.0 (add-capability-registry,
tasks 5.1/5.4).

Two layers, the ``test_integration_hub_contract.py`` pattern:

1. **Schemathesis conformance** over the twelve new operations (``capability``,
   ``capabilityAdapter``, ``capabilityRoute`` + ``/versions``,
   ``capabilityResolution``) driven through the real
   ``integration_hub.router.handler`` via the WSGI harness
   (``integration_hub_wsgi.py``) — status-code conformance, content type, the
   TMF ``Error`` schema, resource schemas, paging headers and ``fields=``;
2. **Pinned explicit cases** for everything the generated requests cannot
   guarantee: the 201/200/400/401/403/404/409/503 matrix, paging totals,
   ``fields=`` allow-lists keeping identity fields, missing
   ``Idempotency-Key`` → 400 ``MissingIdempotencyKey`` and replay, the
   deterministic resolution scenarios (priority, exact AND match, absent
   attribute, default rule, half-open effective window, per-capability manual
   fallback), the side-effect-free resolution query, effective-dated changes
   with no deployment, versioning/audit/capability immutability and the
   threat-model regressions F-1..F-5 relevant to the hub (F-2 unauthorized
   crafted query → 403 before 404, bounded audit target; V-2/V-3/V-4/V-5).

Every test maps to an ``integration-hub`` spec-delta scenario (see
``openspec/changes/add-capability-registry/factory/test-report.md``).

Run (from the repository root; schemathesis is ephemeral)::

    uv run --with schemathesis pytest tests/contract/test_capability_routing_contract.py -q
"""

from __future__ import annotations

import copy
import json
import os
import uuid
from typing import Any

import pytest
import yaml

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from integration_hub_wsgi import (
    INTEGRATION_ENGINEER_CALLER,
    M2M_CALLER,
    PM_CALLER,
    app,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    install_aws,
    policy_calls,
    reset_harness,
    seed_system,
    set_caller,
    set_policy,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

BASE = "/tmf-api/integrationHubManagement/v5"
CAPABILITY = f"{BASE}/capability"
ADAPTERS = f"{BASE}/capabilityAdapter"
ROUTES = f"{BASE}/capabilityRoute"
RESOLUTION = f"{BASE}/capabilityResolution"

#: The twelve new operations' (method, path-template) pairs (the
#: capability-routing surface — design §1.1; contract 1.3.0).
NEW_OPERATIONS: list[tuple[str, str]] = [
    ("GET", CAPABILITY),
    ("POST", CAPABILITY),
    ("GET", f"{CAPABILITY}/{{id}}"),
    ("GET", ADAPTERS),
    ("POST", ADAPTERS),
    ("GET", f"{ADAPTERS}/{{id}}"),
    ("GET", ROUTES),
    ("POST", ROUTES),
    ("GET", f"{ROUTES}/{{id}}"),
    ("PATCH", f"{ROUTES}/{{id}}"),
    ("GET", f"{ROUTES}/{{id}}/versions"),
    ("GET", RESOLUTION),
]

#: Missing / unknown ids the error-shape matrix uses.
UNKNOWN_CAPABILITY_ID = "1a2b3c4d-0000-4000-8000-00000000dead"
UNKNOWN_ADAPTER_ID = "2b3c4d5e-0000-4000-8000-00000000dead"
UNKNOWN_ROUTE_ID = "3c4d5e6f-0000-4000-8000-00000000dead"


# --------------------------------------------------------------------------
# Fixtures (the test_integration_hub_contract.py pattern)
# --------------------------------------------------------------------------


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_aws() -> Any:
    """The moto-backed AWS data planes for the whole module."""
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2")
        install_aws()
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL, policy fake and idempotency store before every test."""
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _hub_caller_injection() -> Any:
    """Scope the hub's caller injection to this module's tests (m-0200)."""
    with caller_injection():
        yield


_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Clear the idempotency store before every generated case."""
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


schema = schemathesis.openapi.from_wsgi("/openapi.json", app).include(
    path_regex=(
        r"^/tmf-api/integrationHubManagement/v5/"
        r"(capability|capabilityAdapter|capabilityRoute|capabilityResolution)(/|$)"
    )
)


@parametrize(hub_capability_routing=schema)
def test_integration_hub__capability_routing__conforms_to_contract(case) -> None:
    """Every generated request against the twelve new operations answers per
    the OpenAPI contract: declared status, content type, TMF ``Error`` shape on
    failures, resource schemas on successes, paging headers and ``fields=``
    allow-lists. The harness injects no bearer for generated cases, so the
    deployed 401 ``MissingToken`` path is exercised for every operation;
    ``positive_data_acceptance`` is excluded for the same reason the delivered
    hub contract suite excludes it (generated bodies reference unseeded ids /
    domain validation)."""
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _assert_tmf_error(result: Any, status: int, reason: str | None = None) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"
    if reason is not None:
        assert result.body["reason"] == reason, result.body


def _rows(table: str) -> list[dict[str, Any]]:
    return list((dsql().tables.get(table) or {}).values())


def _seed_acme_system(
    system_id: str = "acme-fulfillment", **extra: Any
) -> dict[str, Any]:
    """Seed a registered fulfillment system with two declared operations."""
    return seed_system(
        dsql(),
        system_id=system_id,
        base_url=f"https://{system_id}.test",
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
            },
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/devices/provisions",
                "completion": "sync",
                "externalRefPath": "$.deviceId",
            },
        ],
        **extra,
    )


def _create_capability(
    name: str,
    *,
    description: str = "Capability under test",
    key: str | None = None,
) -> Any:
    body: dict[str, Any] = {"name": name, "description": description}
    headers = {"Idempotency-Key": key or f"cap-{uuid.uuid4()}"}
    return call("POST", CAPABILITY, headers=headers, json_body=body)


def _create_adapter(
    capability: str,
    system_id: str = "acme-fulfillment",
    operation: str = "activateService",
    *,
    key: str | None = None,
) -> Any:
    return call(
        "POST",
        ADAPTERS,
        headers={"Idempotency-Key": key or f"adp-{uuid.uuid4()}"},
        json_body={
            "capability": capability,
            "systemId": system_id,
            "operation": operation,
        },
    )


def _create_route(
    capability: str,
    adapter_id: str,
    *,
    conditions: dict[str, str] | None = None,
    priority: int = 10,
    effective_from: str = "2026-12-01T00:00:00Z",
    effective_to: str | None = None,
    key: str | None = None,
) -> Any:
    body: dict[str, Any] = {
        "capability": capability,
        "conditions": conditions if conditions is not None else {},
        "priority": priority,
        "adapterId": adapter_id,
        "effectiveFrom": effective_from,
    }
    if effective_to is not None:
        body["effectiveTo"] = effective_to
    return call(
        "POST",
        ROUTES,
        headers={"Idempotency-Key": key or f"rte-{uuid.uuid4()}"},
        json_body=body,
    )


def _seed_routed(
    *,
    capability: str = "provisionDevice",
    system_id: str = "acme-fulfillment",
    operation: str = "provisionDevice",
    conditions: dict[str, str] | None = None,
    priority: int = 10,
    effective_from: str = "2026-12-01T00:00:00Z",
) -> dict[str, dict[str, Any]]:
    """Register a capability, an adapter and a routing rule; return resources."""
    _seed_acme_system(system_id)
    cap = _create_capability(capability)
    assert cap.status == 201, cap.body
    adapter = _create_adapter(capability, system_id, operation)
    assert adapter.status == 201, adapter.body
    route = _create_route(
        capability,
        adapter.body["id"],
        conditions=conditions,
        priority=priority,
        effective_from=effective_from,
    )
    assert route.status == 201, route.body
    return {"capability": cap.body, "adapter": adapter.body, "route": route.body}


# ==========================================================================
# Contract surface: security, 401/403/404/409/503, paging, fields=,
# idempotency
# ==========================================================================


def test_capability_routing__every_new_operation_requires_a_token() -> None:
    """Every new operation answers a missing bearer with a TMF-shaped 401 and
    writes nothing (integration-hub › Capability and routing configuration
    requires integration-engineer authorization)."""
    for method, path in NEW_OPERATIONS:
        result = call(
            method,
            path,
            headers={"Authorization": ""},
            json_body={} if method in ("POST", "PATCH") else None,
        )
        _assert_tmf_error(result, 401)
    assert _rows("hub_capability") == []
    assert _rows("hub_capability_adapter") == []
    assert _rows("hub_capability_route") == []


def test_capability_routing__every_new_path_declares_the_global_security_scheme() -> (
    None
):
    """The contract declares the global Cognito bearer security scheme and the
    new operations inherit it (no anonymous new operation)."""
    from pathlib import Path

    contract = (
        Path(__file__).resolve().parents[2]
        / "contracts"
        / "openapi"
        / "integration-hub.yaml"
    )
    doc = yaml.safe_load(contract.read_text())
    assert doc.get("security") == [{"cognitoBearer": []}]
    assert "cognitoBearer" in doc["components"]["securitySchemes"]
    for method, path in NEW_OPERATIONS:
        operation = doc["paths"][path][method.lower()]
        # Either inherits the top-level security or declares a non-empty one.
        assert operation.get("security", doc["security"]) == [{"cognitoBearer": []}]


def test_capability_routing__status_matrix_404_400_409_and_tmf_shape() -> None:
    """Unknown ids are TMF 404; malformed bodies/queries are 400 naming the
    failing field via the TMF Error body; duplicate capability names and
    priorities are 409; nothing is stored on rejection."""
    _seed_acme_system()
    # Unknown ids → 404 TMF shape.
    for path in (
        f"{CAPABILITY}/{UNKNOWN_CAPABILITY_ID}",
        f"{ADAPTERS}/{UNKNOWN_ADAPTER_ID}",
        f"{ROUTES}/{UNKNOWN_ROUTE_ID}",
        f"{ROUTES}/{UNKNOWN_ROUTE_ID}/versions",
    ):
        _assert_tmf_error(call("GET", path), 404)
    _assert_tmf_error(call("GET", f"{CAPABILITY}/cap-does-not-exist"), 404)
    _assert_tmf_error(call("GET", f"{ADAPTERS}/ca-does-not-exist"), 404)

    # Missing Idempotency-Key → 400 MissingIdempotencyKey on the three creates.
    for path, body in (
        (CAPABILITY, {"name": "activateService"}),
        (
            ADAPTERS,
            {
                "capability": "activateService",
                "systemId": "acme-fulfillment",
                "operation": "activateService",
            },
        ),
        (
            ROUTES,
            {
                "capability": "activateService",
                "conditions": {},
                "priority": 10,
                "adapterId": UNKNOWN_ADAPTER_ID,
                "effectiveFrom": "2026-12-01T00:00:00Z",
            },
        ),
    ):
        _assert_tmf_error(
            call("POST", path, json_body=body), 400, "MissingIdempotencyKey"
        )

    # Malformed resolution query → 400 naming the field.
    _assert_tmf_error(
        call("GET", f"{RESOLUTION}?capability=activateService&instant=tomorrow"), 400
    )

    # Duplicate capability name → 409 naming the name, only one row.
    assert _create_capability("activateService").status == 201
    dup = _create_capability("activateService")
    _assert_tmf_error(dup, 409, "StateConflict")
    assert "activateService" in json.dumps(dup.body)
    assert len(_rows("hub_capability")) == 1

    # Nothing else was stored by the rejected requests.
    assert _rows("hub_capability_adapter") == []
    assert _rows("hub_capability_route") == []


def test_capability_routing__paging_headers_on_new_collections() -> None:
    """Collections carry ``X-Total-Count`` and ``X-Result-Count`` consistent
    with ``offset``/``limit`` (integration-hub › Capability vocabulary is a
    TMF630-style registry; › Routing rule collection is filterable by
    capability and paginated)."""
    _seed_acme_system()
    for i in range(3):
        assert _create_capability(f"cap{i}").status == 201
    page = call("GET", f"{CAPABILITY}?offset=0&limit=2")
    assert page.status == 200, page.body
    assert page.headers.get("x-total-count") == "3"
    assert page.headers.get("x-result-count") == "2"
    assert len(page.body["capability"]) == 2

    # Route collection paging + capability filter.
    cap = _create_capability("provisionDevice")
    assert cap.status == 201
    adapter = _create_adapter("provisionDevice", "acme-fulfillment", "provisionDevice")
    assert adapter.status == 201
    for priority in (10, 20, 30):
        assert (
            _create_route(
                "provisionDevice", adapter.body["id"], priority=priority
            ).status
            == 201
        )
    filtered = call("GET", f"{ROUTES}?capability=provisionDevice&offset=0&limit=2")
    assert filtered.status == 200, filtered.body
    assert filtered.headers.get("x-total-count") == "3"
    assert filtered.headers.get("x-result-count") == "2"
    assert all(
        rule["capability"] == "provisionDevice"
        for rule in filtered.body["capabilityRoute"]
    )


@pytest.mark.parametrize(
    ("path", "fields", "unknown"),
    [
        (CAPABILITY, "name", "bogus"),
        (ADAPTERS, "capability", "bogus"),
        (ROUTES, "conditions", "bogus"),
    ],
)
def test_capability_routing__fields_allow_list_keeps_identity_and_rejects_unknown(
    path: str, fields: str, unknown: str
) -> None:
    """``fields=`` keeps ``id``/``href``/``@type`` and returns only the
    requested attributes; an unknown attribute is a TMF 400 naming it
    (Global constraints: TMF630)."""
    _seed_acme_system()
    cap = _create_capability("provisionDevice")
    assert cap.status == 201, cap.body
    if path == ADAPTERS:
        assert (
            _create_adapter(
                "provisionDevice", "acme-fulfillment", "provisionDevice"
            ).status
            == 201
        )
    elif path == ROUTES:
        adapter = _create_adapter(
            "provisionDevice", "acme-fulfillment", "provisionDevice"
        )
        assert adapter.status == 201
        assert _create_route("provisionDevice", adapter.body["id"]).status == 201
    ok = call("GET", f"{path}?fields={fields}")
    assert ok.status == 200, ok.body
    items = next(iter(ok.body.values()))
    item = items[0]
    assert {"id", "href", "@type"} <= set(item)
    assert fields in item
    bad = call("GET", f"{path}?fields={unknown}")
    _assert_tmf_error(bad, 400)
    assert unknown in json.dumps(bad.body)


def test_capability_routing__idempotent_creates_replay_original_identity() -> None:
    """An ``Idempotency-Key`` replay returns the original status + identity
    with no second entry or version; different keys create separate entries
    (integration-hub › Capability and routing configuration creation is
    idempotent)."""
    _seed_acme_system()
    assert _create_capability("provisionDevice").status == 201

    first = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice", key="key-1"
    )
    assert first.status == 201, first.body
    replay = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice", key="key-1"
    )
    assert replay.status == 201
    assert replay.body["id"] == first.body["id"]
    assert len(_rows("hub_capability_adapter")) == 1

    second = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice", key="key-2"
    )
    third = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice", key="key-3"
    )
    assert second.status == third.status == 201
    assert second.body["id"] != third.body["id"]
    assert len(_rows("hub_capability_adapter")) == 3

    # A route creation replay returns the original rule with one version.
    route_first = _create_route(
        "provisionDevice",
        first.body["id"],
        priority=10,
        conditions={"vendor": "ACME"},
        key="route-key-1",
    )
    assert route_first.status == 201, route_first.body
    route_replay = _create_route(
        "provisionDevice",
        first.body["id"],
        priority=10,
        conditions={"vendor": "ACME"},
        key="route-key-1",
    )
    assert route_replay.status == 201
    assert route_replay.body["id"] == route_first.body["id"]
    assert len(_rows("hub_capability_route")) == 1
    assert len(_rows("hub_capability_route_version")) == 1


# ==========================================================================
# Authorization matrix (401/403/503 + allow)
# ==========================================================================


def test_capability_routing__authorization_matrix_401_403_503_and_allow() -> None:
    """Missing token 401; CPM 403 on create adapter/route and on reads of the
    collection/rule/resolution; policy outage 503 fail closed;
    integrationEngineer can create and read (integration-hub › Capability and
    routing enforcement)."""
    _seed_acme_system()
    # Seeded Cedar model: only integrationEngineer/admin hold the hub actions;
    # the customerProjectManager holds none (F-01) — reads included.
    set_policy("seeded")
    set_caller(PM_CALLER)
    _assert_tmf_error(
        _create_adapter("provisionDevice", "acme-fulfillment", "provisionDevice"),
        403,
    )
    _assert_tmf_error(_create_route("provisionDevice", UNKNOWN_ADAPTER_ID), 403)
    _assert_tmf_error(call("GET", CAPABILITY), 403)
    _assert_tmf_error(call("GET", f"{ROUTES}/{UNKNOWN_ROUTE_ID}"), 403)
    _assert_tmf_error(call("GET", f"{RESOLUTION}?capability=activateService"), 403)
    assert _rows("hub_capability_adapter") == []
    assert _rows("hub_capability_route") == []

    # Policy outage → fail-closed 503.
    set_caller(INTEGRATION_ENGINEER_CALLER)
    set_policy("unavailable")
    _assert_tmf_error(call("GET", CAPABILITY), 503, "PolicyServiceUnavailable")

    # Authorized integration engineer: create then read the collection.
    set_policy("seeded")
    created = _create_capability("activateService")
    assert created.status == 201, created.body
    collection = call("GET", CAPABILITY)
    assert collection.status == 200, collection.body
    assert any(
        item["name"] == "activateService" for item in collection.body["capability"]
    )

    # The orchestration M2M client is not an integration engineer: it cannot
    # manage or read capability configuration (seeded User-role model denies
    # the client; the named-Client resolveCapability grant is pinned in
    # infra/test/capability-routing-stack.test.ts). With the policy allow the
    # resolution call itself answers 200.
    set_caller(M2M_CALLER)
    set_policy("seeded")
    _assert_tmf_error(_create_capability("m2mAttempt"), 403)
    _assert_tmf_error(call("GET", CAPABILITY), 403)
    set_policy("allow")
    resolution = call("GET", f"{RESOLUTION}?capability=activateService")
    assert resolution.status == 200, resolution.body
    assert resolution.body["adapterKind"] == "manual"


def test_capability_routing__policy_force_fail_returns_503_with_failed_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The test-only ``GALAXY_POLICY_FORCE_FAIL=true`` toggle yields a 503
    ``PolicyServiceUnavailable`` with a failed ``identity_audit_entry``
    (threat-model V-2; Global constraints)."""
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    result = call("GET", CAPABILITY)
    _assert_tmf_error(result, 503, "PolicyServiceUnavailable")
    audit = _rows("identity_audit_entry")
    assert len(audit) == 1
    assert audit[0]["outcome"] == "failed"
    assert audit[0]["action"] == "request.unavailable"


# ==========================================================================
# Capability vocabulary, adapters and routing rules (pinned scenarios)
# ==========================================================================


def test_capability_routing__register_read_unknown_invalid_duplicate() -> None:
    """Scenarios: Register a capability; Reading an unknown capability returns
    a TMF 404; An invalid capability name is rejected; A duplicate capability
    name is a conflict."""
    created = _create_capability(
        "activateService", description="Activate a service at a site"
    )
    assert created.status == 201, created.body
    assert created.headers.get("location") == created.body["href"]
    assert uuid.UUID(created.body["id"])
    assert created.body["@type"] == "Capability"
    assert created.body["name"] == "activateService"
    assert created.body["description"] == "Activate a service at a site"

    by_id = call("GET", f"{CAPABILITY}/{created.body['id']}")
    assert by_id.status == 200, by_id.body
    assert by_id.body["name"] == "activateService"

    _assert_tmf_error(call("GET", f"{CAPABILITY}/cap-does-not-exist"), 404)

    invalid = _create_capability("Activate Service")
    _assert_tmf_error(invalid, 400)
    assert "Activate Service" in json.dumps(invalid.body)
    assert len(_rows("hub_capability")) == 1

    dup = _create_capability("activateService")
    _assert_tmf_error(dup, 409)
    assert "activateService" in json.dumps(dup.body)
    assert len(_rows("hub_capability")) == 1


def test_capability_routing__adapter_reference_validation() -> None:
    """Scenarios: Create a capability adapter; An adapter naming an
    unregistered capability is rejected; An adapter naming an unregistered
    system is rejected; An adapter naming an undeclared operation is rejected;
    Reading an unknown adapter returns a TMF 404."""
    _seed_acme_system()
    assert _create_capability("provisionDevice").status == 201

    created = _create_adapter("provisionDevice", "acme-fulfillment", "provisionDevice")
    assert created.status == 201, created.body
    assert created.body["@type"] == "CapabilityAdapter"
    assert created.body["capability"] == "provisionDevice"
    assert created.body["systemId"] == "acme-fulfillment"
    assert created.body["operation"] == "provisionDevice"
    assert uuid.UUID(created.body["id"])
    read = call("GET", f"{ADAPTERS}/{created.body['id']}")
    assert read.status == 200, read.body
    assert read.body["capability"] == "provisionDevice"

    unknown_cap = _create_adapter(
        "teleportCustomer", "acme-fulfillment", "provisionDevice"
    )
    _assert_tmf_error(unknown_cap, 400)
    assert "teleportCustomer" in json.dumps(unknown_cap.body)

    unknown_system = _create_adapter(
        "provisionDevice", "ghost-system", "provisionDevice"
    )
    _assert_tmf_error(unknown_system, 400)
    assert "ghost-system" in json.dumps(unknown_system.body)

    # System acme-fulfillment declares activateService/provisionDevice but not
    # the requested operation here (use a second system that declares only
    # activateService).
    seed_system(
        dsql(),
        system_id="narrow-system",
        base_url="https://narrow-system.test",
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
            }
        ],
    )
    undeclared = _create_adapter("provisionDevice", "narrow-system", "provisionDevice")
    _assert_tmf_error(undeclared, 400)
    assert "provisionDevice" in json.dumps(undeclared.body)
    assert "narrow-system" in json.dumps(undeclared.body)

    _assert_tmf_error(call("GET", f"{ADAPTERS}/ca-does-not-exist"), 404)
    assert len(_rows("hub_capability_adapter")) == 1


def test_capability_routing__route_create_filter_and_default_rule() -> None:
    """Scenarios: Create a routing rule with conditions and an effective
    window; Routing rule collection is filterable by capability and paginated;
    A default rule with no conditions is accepted."""
    _seed_acme_system()
    assert _create_capability("provisionDevice").status == 201
    adapter = _create_adapter("provisionDevice", "acme-fulfillment", "provisionDevice")
    assert adapter.status == 201, adapter.body

    created = _create_route(
        "provisionDevice",
        adapter.body["id"],
        conditions={"vendor": "ACME", "region": "US"},
        priority=10,
        effective_from="2026-12-01T00:00:00Z",
    )
    assert created.status == 201, created.body
    assert created.body["@type"] == "CapabilityRoute"
    assert created.body["conditions"] == {"vendor": "ACME", "region": "US"}
    assert created.body["priority"] == 10
    assert created.body["adapterId"] == adapter.body["id"]
    assert created.body["effectiveFrom"] == "2026-12-01T00:00:00Z"
    assert created.body["effectiveTo"] is None
    read = call("GET", f"{ROUTES}/{created.body['id']}")
    assert read.status == 200, read.body
    assert read.body["conditions"] == {"vendor": "ACME", "region": "US"}

    # Default (empty conditions) rule.
    assert _create_capability("scheduleInstall").status == 201
    schedule_adapter = _create_adapter(
        "scheduleInstall", "acme-fulfillment", "provisionDevice"
    )
    assert schedule_adapter.status == 201, schedule_adapter.body
    default = _create_route(
        "scheduleInstall",
        schedule_adapter.body["id"],
        conditions={},
        priority=100,
        effective_from="2026-12-01T00:00:00Z",
    )
    assert default.status == 201, default.body
    assert default.body["conditions"] == {}

    # Collection filter by capability excludes the other capability's rule.
    assert _create_capability("activateService").status == 201
    activate_adapter = _create_adapter(
        "activateService", "acme-fulfillment", "activateService"
    )
    assert activate_adapter.status == 201, activate_adapter.body
    assert (
        _create_route("activateService", activate_adapter.body["id"], priority=1).status
        == 201
    )
    filtered = call("GET", f"{ROUTES}?capability=provisionDevice&offset=0&limit=10")
    assert filtered.status == 200, filtered.body
    assert filtered.headers.get("x-total-count") == "1"
    assert all(
        rule["capability"] == "provisionDevice"
        for rule in filtered.body["capabilityRoute"]
    )


def test_capability_routing__route_validation_matrix() -> None:
    """Scenarios: unknown condition attribute, empty condition value, invalid
    window, adapter of another capability, duplicate priority, unregistered
    capability — all rejected TMF-shaped with nothing stored."""
    _seed_acme_system()
    assert _create_capability("provisionDevice").status == 201
    assert _create_capability("activateService").status == 201
    provision_adapter = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice"
    )
    assert provision_adapter.status == 201, provision_adapter.body
    activate_adapter = _create_adapter(
        "activateService", "acme-fulfillment", "activateService"
    )
    assert activate_adapter.status == 201, activate_adapter.body

    unknown_condition = _create_route(
        "provisionDevice", provision_adapter.body["id"], conditions={"country": "US"}
    )
    _assert_tmf_error(unknown_condition, 400)
    assert "country" in json.dumps(unknown_condition.body)

    empty_value = _create_route(
        "provisionDevice", provision_adapter.body["id"], conditions={"vendor": ""}
    )
    _assert_tmf_error(empty_value, 400)
    assert "vendor" in json.dumps(empty_value.body)

    inverted = _create_route(
        "provisionDevice",
        provision_adapter.body["id"],
        effective_from="2026-12-01T00:00:00Z",
        effective_to="2026-11-01T00:00:00Z",
    )
    _assert_tmf_error(inverted, 400)
    assert "effectiveTo" in json.dumps(inverted.body)

    other_adapter = _create_route("provisionDevice", activate_adapter.body["id"])
    _assert_tmf_error(other_adapter, 400)
    assert "provisionDevice" in json.dumps(other_adapter.body)
    assert activate_adapter.body["id"] in json.dumps(other_adapter.body)

    unregistered = _create_route("teleportCustomer", provision_adapter.body["id"])
    _assert_tmf_error(unregistered, 400)
    assert "teleportCustomer" in json.dumps(unregistered.body)

    first = _create_route("provisionDevice", provision_adapter.body["id"], priority=10)
    assert first.status == 201, first.body
    dup = _create_route("provisionDevice", provision_adapter.body["id"], priority=10)
    _assert_tmf_error(dup, 409, "StateConflict")
    assert first.body["id"] in json.dumps(dup.body)
    assert len(_rows("hub_capability_route")) == 1


def test_capability_routing__route_versioning_audit_and_capability_immutable() -> None:
    """Scenarios: Updating a routing rule creates a new version and an audit
    record; Patching a routing rule's capability is refused."""
    _seed_acme_system()
    assert _create_capability("provisionDevice").status == 201
    assert _create_capability("activateService").status == 201
    adapter = _create_adapter("provisionDevice", "acme-fulfillment", "provisionDevice")
    assert adapter.status == 201, adapter.body
    created = _create_route(
        "provisionDevice",
        adapter.body["id"],
        conditions={"vendor": "ACME"},
        priority=10,
        effective_from="2026-12-01T00:00:00Z",
    )
    assert created.status == 201, created.body
    route_id = created.body["id"]

    patched = call(
        "PATCH",
        f"{ROUTES}/{route_id}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={
            "conditions": {"vendor": "ACME", "region": "US"},
            "effectiveTo": "2027-01-01T00:00:00Z",
        },
    )
    assert patched.status == 200, patched.body
    assert patched.body["version"] == 2
    assert patched.body["conditions"] == {"vendor": "ACME", "region": "US"}
    assert patched.body["effectiveTo"] == "2027-01-01T00:00:00Z"

    versions = call("GET", f"{ROUTES}/{route_id}/versions")
    assert versions.status == 200, versions.body
    rows = versions.body["capabilityRouteVersion"]
    assert len(rows) == 2
    by_version = {row["version"]: row for row in rows}
    assert by_version[1]["action"] == "created"
    assert by_version[1]["snapshot"]["conditions"] == {"vendor": "ACME"}
    assert by_version[2]["action"] == "updated"
    assert by_version[2]["actor"] == "engineer-contract-sub"
    assert "conditions" in by_version[2]["changedFields"]
    assert "effectiveTo" in by_version[2]["changedFields"]
    assert by_version[2]["snapshot"]["conditions"] == {
        "vendor": "ACME",
        "region": "US",
    }

    refused = call(
        "PATCH",
        f"{ROUTES}/{route_id}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"capability": "activateService"},
    )
    _assert_tmf_error(refused, 400)
    assert "capability" in json.dumps(refused.body)
    unchanged = call("GET", f"{ROUTES}/{route_id}")
    assert unchanged.body["capability"] == "provisionDevice"


# ==========================================================================
# Deterministic resolution, side-effect-free query and effective dates
# ==========================================================================


def test_capability_routing__resolution_smallest_priority_mismatch_and_default() -> (
    None
):
    """Scenarios: The matching rule with the smallest priority wins; A rule
    with a mismatching condition does not match; A default rule matches any
    context."""
    _seed_acme_system()
    assert _create_capability("activateService").status == 201
    assert _create_capability("scheduleInstall").status == 201
    acme = _create_adapter("activateService", "acme-fulfillment", "activateService")
    shared = _create_adapter("activateService", "acme-fulfillment", "activateService")
    assert acme.status == 201 and shared.status == 201
    assert (
        _create_route(
            "activateService",
            acme.body["id"],
            conditions={"region": "US"},
            priority=20,
        ).status
        == 201
    )
    assert (
        _create_route(
            "activateService",
            acme.body["id"],
            conditions={"region": "US", "vendor": "ACME"},
            priority=5,
        ).status
        == 201
    )

    winner = call(
        "GET",
        f"{RESOLUTION}?capability=activateService&region=US&vendor=ACME",
    )
    assert winner.status == 200, winner.body
    assert winner.body["adapterKind"] == "automated"
    assert winner.body["adapterId"] == acme.body["id"]

    mismatch = call(
        "GET",
        f"{RESOLUTION}?capability=activateService&region=US&vendor=BETA",
    )
    assert mismatch.status == 200, mismatch.body
    # The region-only rule still matches BETA (priority 20) — isolate the
    # mismatching-condition case with a capability whose only rule requires
    # ACME.
    assert mismatch.body["adapterKind"] == "automated"

    assert _create_capability("provisionDevice").status == 201
    provision = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice"
    )
    assert provision.status == 201
    assert (
        _create_route(
            "provisionDevice", provision.body["id"], conditions={"vendor": "ACME"}
        ).status
        == 201
    )
    no_match = call("GET", f"{RESOLUTION}?capability=provisionDevice&vendor=BETA")
    assert no_match.status == 200, no_match.body
    assert no_match.body["adapterKind"] == "manual"

    # Default rule (zero conditions) matches any context, after any
    # matching specific rule.
    schedule = _create_adapter("scheduleInstall", "acme-fulfillment", "provisionDevice")
    assert schedule.status == 201
    assert (
        _create_route(
            "scheduleInstall",
            schedule.body["id"],
            conditions={},
            priority=100,
        ).status
        == 201
    )
    default = call("GET", f"{RESOLUTION}?capability=scheduleInstall&vendor=BETA")
    assert default.status == 200, default.body
    assert default.body["adapterKind"] == "automated"
    assert default.body["adapterId"] == schedule.body["id"]


def test_capability_routing__resolution_effective_window_is_half_open() -> None:
    """Scenario: A rule applies only within its effective window — exact
    ``effectiveFrom`` inclusive, exact ``effectiveTo`` exclusive."""
    _seed_acme_system()
    assert _create_capability("provisionDevice").status == 201
    adapter = _create_adapter("provisionDevice", "acme-fulfillment", "provisionDevice")
    assert adapter.status == 201
    assert (
        _create_route(
            "provisionDevice",
            adapter.body["id"],
            priority=10,
            effective_from="2027-01-01T00:00:00Z",
            effective_to="2028-01-01T00:00:00Z",
        ).status
        == 201
    )

    before = call(
        "GET",
        f"{RESOLUTION}?capability=provisionDevice&instant=2026-12-31T23:59:59Z",
    )
    assert before.status == 200 and before.body["adapterKind"] == "manual"
    inside = call(
        "GET",
        f"{RESOLUTION}?capability=provisionDevice&instant=2027-01-01T00:00:00Z",
    )
    assert inside.status == 200 and inside.body["adapterId"] == adapter.body["id"]
    at_end = call(
        "GET",
        f"{RESOLUTION}?capability=provisionDevice&instant=2028-01-01T00:00:00Z",
    )
    assert at_end.status == 200 and at_end.body["adapterKind"] == "manual"


def test_capability_routing__resolution_is_repeatable_and_queryable_without_side_effects() -> (
    None
):
    """Scenarios: The same input resolves identically on repetition;
    Resolution query returns the selected automated adapter; Resolution query
    returns the manual fallback when no rule matches; An invalid resolution
    query is rejected. The query writes nothing, calls no target and emits no
    event."""
    _seed_acme_system()
    assert _create_capability("activateService").status == 201
    adapter = _create_adapter("activateService", "acme-fulfillment", "activateService")
    assert adapter.status == 201
    route = _create_route(
        "activateService",
        adapter.body["id"],
        conditions={"vendor": "ACME", "region": "US"},
        priority=10,
    )
    assert route.status == 201
    before_route_rows = copy.deepcopy(_rows("hub_capability_route"))
    before_outbox = _rows("hub_outbox")

    query = (
        f"{RESOLUTION}?capability=activateService&vendor=ACME&region=US"
        "&instant=2026-12-15T10:00:00Z"
    )
    first = call("GET", query)
    second = call("GET", query)
    assert first.status == 200, first.body
    assert second.status == 200, second.body
    assert first.body == second.body
    assert first.body["capability"] == "activateService"
    assert first.body["instant"] == "2026-12-15T10:00:00Z"
    assert first.body["resolvedAt"] == first.body["instant"]
    assert first.body["adapterKind"] == "automated"
    assert first.body["adapterId"] == adapter.body["id"]
    assert first.body["routingRuleId"] == route.body["id"]
    assert first.body["routingRuleVersion"] == 1
    assert first.body["systemId"] == "acme-fulfillment"
    assert first.body["operation"] == "activateService"
    assert first.body["completionMode"] == "callback"

    manual = call(
        "GET",
        f"{RESOLUTION}?capability=activateService&vendor=GAMMA&instant=2026-12-15T10:00:00Z",
    )
    assert manual.status == 200, manual.body
    assert manual.body["adapterKind"] == "manual"
    for absent in (
        "adapterId",
        "routingRuleId",
        "systemId",
        "operation",
        "completionMode",
    ):
        assert absent not in manual.body, f"manual fallback must not report {absent}"

    _assert_tmf_error(call("GET", f"{RESOLUTION}?capability=teleportCustomer"), 404)
    _assert_tmf_error(
        call("GET", f"{RESOLUTION}?capability=activateService&instant=tomorrow"), 400
    )
    _assert_tmf_error(
        call("GET", f"{RESOLUTION}?capability=activateService&unknownKey=x"), 400
    )

    # Side-effect-free: no configuration or outbox change, no target call.
    assert _rows("hub_capability_route") == before_route_rows
    assert _rows("hub_outbox") == before_outbox


def test_capability_routing__manual_fallback_is_per_capability() -> None:
    """Scenarios: A capability with no matching route resolves to its manual
    adapter; Manual fallback is resolved per capability."""
    _seed_acme_system()
    assert _create_capability("provisionDevice").status == 201
    assert _create_capability("activateService").status == 201
    assert _create_capability("scheduleInstall").status == 201
    gamma = _create_adapter("activateService", "acme-fulfillment", "activateService")
    assert gamma.status == 201
    assert (
        _create_route(
            "activateService",
            gamma.body["id"],
            conditions={"vendor": "GAMMA"},
            priority=10,
        ).status
        == 201
    )
    shared = _create_adapter("scheduleInstall", "acme-fulfillment", "provisionDevice")
    assert shared.status == 201
    assert (
        _create_route(
            "scheduleInstall", shared.body["id"], conditions={}, priority=100
        ).status
        == 201
    )

    provision = call("GET", f"{RESOLUTION}?capability=provisionDevice&vendor=GAMMA")
    assert provision.status == 200 and provision.body["adapterKind"] == "manual"
    activate = call("GET", f"{RESOLUTION}?capability=activateService&vendor=GAMMA")
    assert activate.status == 200
    assert activate.body["adapterId"] == gamma.body["id"]
    schedule = call("GET", f"{RESOLUTION}?capability=scheduleInstall&vendor=GAMMA")
    assert schedule.status == 200
    assert schedule.body["adapterId"] == shared.body["id"]
    # The manual outcome for provisionDevice did not change the other results.
    again = call("GET", f"{RESOLUTION}?capability=activateService&vendor=GAMMA")
    assert again.body["adapterId"] == gamma.body["id"]


def test_capability_routing__effective_date_changes_take_effect_without_deploy() -> (
    None
):
    """Scenarios: A scheduled rule takes effect at its effective instant; A
    new vendor adapter is onboarded through adapter and routing configuration
    only; A scheduled routing rule swaps the adapter from its effective
    instant."""
    _seed_acme_system()
    # 1) New vendor adapter onboarded through adapter + routing only.
    vendor_b = seed_system(
        dsql(),
        system_id="vendor-b",
        base_url="https://vendor-b.test",
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "sync",
                "externalRefPath": "$.activationId",
            }
        ],
    )
    assert vendor_b["id"] == "vendor-b"
    assert _create_capability("activateService").status == 201
    adapter = _create_adapter("activateService", "vendor-b", "activateService")
    assert adapter.status == 201, adapter.body
    assert (
        _create_route(
            "activateService",
            adapter.body["id"],
            conditions={"vendor": "VENDOR-B"},
            priority=10,
            effective_from="2026-12-01T00:00:00Z",
        ).status
        == 201
    )
    resolved = call(
        "GET",
        f"{RESOLUTION}?capability=activateService&vendor=VENDOR-B"
        "&instant=2026-12-15T10:00:00Z",
    )
    assert resolved.status == 200, resolved.body
    assert resolved.body["adapterId"] == adapter.body["id"]
    assert resolved.body["systemId"] == "vendor-b"
    assert resolved.body["operation"] == "activateService"

    # 2) Scheduled rule takes effect at its effective instant (no deployment).
    assert _create_capability("provisionDevice").status == 201
    beta = _create_adapter("provisionDevice", "acme-fulfillment", "provisionDevice")
    assert beta.status == 201, beta.body
    assert (
        _create_route(
            "provisionDevice",
            beta.body["id"],
            conditions={"vendor": "BETA"},
            priority=10,
            effective_from="2027-01-01T00:00:00Z",
        ).status
        == 201
    )
    before = call(
        "GET",
        f"{RESOLUTION}?capability=provisionDevice&vendor=BETA"
        "&instant=2026-12-31T23:59:59Z",
    )
    assert before.status == 200 and before.body["adapterKind"] == "manual"
    at = call(
        "GET",
        f"{RESOLUTION}?capability=provisionDevice&vendor=BETA"
        "&instant=2027-01-01T00:00:00Z",
    )
    assert at.status == 200 and at.body["adapterId"] == beta.body["id"]

    # 3) Scheduled swap: a twice-effective rule swaps from its effective
    # instant (the smallest-priority rule wins at each instant).
    assert _create_capability("swapCap").status == 201
    vendor_a_adapter = _create_adapter("swapCap", "acme-fulfillment", "activateService")
    vendor_b_adapter = _create_adapter("swapCap", "vendor-b", "activateService")
    assert vendor_a_adapter.status == 201 and vendor_b_adapter.status == 201
    assert (
        _create_route(
            "swapCap",
            vendor_a_adapter.body["id"],
            conditions={"productSpecificationId": "ps-1"},
            priority=20,
            effective_from="2026-01-01T00:00:00Z",
        ).status
        == 201
    )
    assert (
        _create_route(
            "swapCap",
            vendor_b_adapter.body["id"],
            conditions={"productSpecificationId": "ps-1"},
            priority=10,
            effective_from="2027-01-01T00:00:00Z",
        ).status
        == 201
    )
    old = call(
        "GET",
        f"{RESOLUTION}?capability=swapCap&productSpecificationId=ps-1"
        "&instant=2026-12-31T23:59:59Z",
    )
    assert old.status == 200 and old.body["adapterId"] == vendor_a_adapter.body["id"]
    new = call(
        "GET",
        f"{RESOLUTION}?capability=swapCap&productSpecificationId=ps-1"
        "&instant=2027-01-01T00:00:00Z",
    )
    assert new.status == 200 and new.body["adapterId"] == vendor_b_adapter.body["id"]


def test_capability_routing__no_hub_events_or_target_calls() -> None:
    """The hub emits no events for capability/adapter/route configuration or
    resolution and calls no target (Global constraints: hub emits no events;
    resolution side-effect-free)."""
    setup = _seed_routed(
        capability="provisionDevice",
        conditions={"vendor": "ACME"},
    )
    call(
        "GET",
        f"{RESOLUTION}?capability=provisionDevice&vendor=ACME"
        "&instant=2026-12-15T10:00:00Z",
    )
    call(
        "PATCH",
        f"{ROUTES}/{setup['route']['id']}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"effectiveTo": "2027-01-01T00:00:00Z"},
    )
    assert _rows("hub_outbox") == []
    assert not any("hub_outbox" in sql for sql, _ in dsql().executed)
    # The hub harness's delivery poster (outbound target-callback fast path)
    # recorded nothing for these configuration/resolution calls.
    from integration_hub_wsgi import poster

    assert poster().posts == []


# ==========================================================================
# Threat-model regressions (F-2) — hub side
# ==========================================================================


def test_capability_routing__F2_unauthorized_crafted_query_is_403_before_404() -> None:
    """F-2 regression: an authenticated but unauthorized caller sending a
    crafted or over-long capability query gets 403 before any 404 existence
    disclosure and no unvalidated value reaches the Cedar resource id, the
    audit target or the logs."""
    set_caller(PM_CALLER)
    set_policy("seeded")
    crafted = "x" * 400 + ";drop table hub_capability"
    before_executed = len(dsql().executed)
    result = call("GET", f"{RESOLUTION}?capability={crafted}")
    _assert_tmf_error(result, 403, "Forbidden")
    # No capability lookup ran (no SQL against hub_capability).
    new_sql = [sql for sql, _ in dsql().executed[before_executed:]]
    assert all("hub_capability" not in sql for sql in new_sql)
    # The audit target is bounded to the resource type, never the crafted value.
    audit = _rows("identity_audit_entry")
    assert len(audit) == 1
    assert audit[0]["outcome"] == "denied"
    assert audit[0]["target"] == "Capability"
    assert crafted not in json.dumps(audit)
    # The Cedar request carried no caller-supplied resource id.
    last_call = policy_calls()[-1]
    assert last_call["resource"]["entityType"] == "Capability"
    assert last_call["resource"]["entityId"] == "collection"

    # An authorized caller sending a malformed name gets a 400 naming capability.
    set_caller(INTEGRATION_ENGINEER_CALLER)
    set_policy("allow")
    malformed = call("GET", f"{RESOLUTION}?capability=Activate%20Service")
    _assert_tmf_error(malformed, 400, "InvalidInput")
    assert "capability" in json.dumps(malformed.body)


def test_capability_routing__F2_path_ids_are_bounded_and_resolve_with_no_caller_id() -> (
    None
):
    """F-2 regression: item path ids passed to Cedar are bounded to the id
    pattern; a resolution query authorizes with no caller-supplied resource id
    even for an authorized caller."""
    setup = _seed_routed(capability="provisionDevice")
    policy_calls_before = len(policy_calls())
    result = call(
        "GET",
        f"{RESOLUTION}?capability=provisionDevice&vendor=ACME"
        "&instant=2026-12-15T10:00:00Z",
    )
    assert result.status == 200, result.body
    last_call = policy_calls()[policy_calls_before]
    assert last_call["resource"]["entityType"] == "Capability"
    assert last_call["resource"]["entityId"] == "collection"
    assert last_call["action"]["actionId"] == "resolveCapability"

    # A malformed / over-long route id never becomes the Cedar resource id.
    crafted = "z" * 400
    denied = call("GET", f"{ROUTES}/{crafted}")
    assert denied.status == 404, denied.body
    # Confirm the policy call for the route read used the collection decision
    # resource, not the 400-character string.
    bounded_call = policy_calls()[-1]
    assert crafted not in json.dumps(bounded_call["resource"])
    assert bounded_call["resource"]["entityId"] == "collection"
    assert uuid.UUID(setup["route"]["id"])
