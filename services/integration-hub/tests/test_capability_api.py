"""Capability-routing API tests through the hub router (task 2.3).

Drives ``integration_hub.router.handler`` exactly like API Gateway HTTP API v2
with a fake JWT authenticator, a role-aware Verified Permissions fake modelling
the additive Cedar rules (design §10.2) and the moto DynamoDB idempotency
table from ``hub_env``.

Pins, across the new routes (``capability``, ``capabilityAdapter``,
``capabilityRoute`` + ``/versions`` and ``capabilityResolution``):

- handler-side auth (401 TMF-shaped) and fail-closed Cedar authz
  (``manageCapabilityRouting`` / ``viewCapabilityRouting`` /
  ``resolveCapability`` against ``Capability`` / ``CapabilityAdapter`` /
  ``CapabilityRoute``; integrationEngineer allowed, admin via the delivered
  blanket, orchestration's M2M client only on resolution, CPM denied 403);
- ``GALAXY_POLICY_FORCE_FAIL=true`` → 503 ``PolicyServiceUnavailable`` with a
  ``failed`` audit entry; VP outage likewise; denied write audited with the
  verified actor;
- 201/200/400/401/403/404/409/503 matrix; closed bodies reject
  mass-assignment; TMF630 paging headers and ``fields=`` allow-lists;
- ``Idempotency-Key`` required on the three creates (principal-scoped replay
  returns the original 201 + Location + body with no second row/version; a
  failed command does not consume the key; different keys create separate
  entries);
- no DELETE/PATCH on capability/adapter (negative route matrix → TMF 404 and
  no delete SQL exists), and no hub outbox/events (nothing written on
  rejection, no events for configuration changes);
- the F-2 fix: the resolution query never passes the unvalidated caller value
  as the Cedar resource id/audit target (authorize with no resource id → 403
  before any 404 disclosure; malformed name 400 for an authorized caller;
  audit targets bounded to the name pattern).
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlencode

import pytest
from aws_lambda_powertools import Metrics
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from integration_hub import deps, repository, router
from tests.conftest import seed_system

BASE = "/tmf-api/integrationHubManagement/v5"

ENGINEER = Caller(kind="user", subject="eng-1", roles=("integrationEngineer",))
ADMIN = Caller(kind="user", subject="admin-1", roles=("admin",))
CPM = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
ORDER_OPS = Caller(kind="user", subject="ops-1", roles=("orderOperations",))
ORCH_M2M = Caller(kind="client", subject="orchestration-client", roles=())
OTHER_M2M = Caller(kind="client", subject="other-client", roles=())

MISSING_ID = str(uuid.uuid4())

#: The contract's Cedar actions and entity types for the new routes (§10.2/§10.3).
ACTION_MANAGE = "manageCapabilityRouting"
ACTION_VIEW = "viewCapabilityRouting"
ACTION_RESOLVE = "resolveCapability"


# --------------------------------------------------------------------------
# Policy fake (models the additive Cedar rules)
# --------------------------------------------------------------------------


def _roles_of(
    principal: dict[str, Any], entities: list[dict[str, Any]] | None
) -> set[str]:
    for entity in entities or []:
        if entity.get("identifier") == principal:
            role_set = entity.get("attributes", {}).get("roles", {}).get("set", [])
            return {
                str(item["string"])
                for item in role_set
                if isinstance(item, dict) and "string" in item
            }
    return set()


class RolePolicyFake:
    """A small policy-client fake implementing the role + named-Client rules."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.unavailable = False

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None = None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
            }
        )
        if self.unavailable:
            raise RuntimeError("VP unavailable")
        action_id = action["actionId"]
        entity_type = resource["entityType"]
        if principal["entityType"] == "User":
            roles = _roles_of(principal, entities)
            if "admin" in roles:
                return IsAuthorizedResult(decision="ALLOW")
            if "integrationEngineer" in roles and action_id in (
                ACTION_MANAGE,
                ACTION_VIEW,
                ACTION_RESOLVE,
            ):
                allowed = (
                    {"Capability"}
                    if action_id == ACTION_RESOLVE
                    else {"Capability", "CapabilityAdapter", "CapabilityRoute"}
                )
                if entity_type in allowed:
                    return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="EXPLICIT_DENY")
        if principal["entityType"] == "Client":
            if (
                action_id == ACTION_RESOLVE
                and principal["entityId"] == "orchestration-client"
                and entity_type == "Capability"
            ):
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="EXPLICIT_DENY")
        return IsAuthorizedResult(decision="EXPLICIT_DENY")


# --------------------------------------------------------------------------
# API harness
# --------------------------------------------------------------------------


class Api:
    """Drives ``router.handler`` and decodes the proxy response."""

    def __init__(
        self,
        db: Any,
        policy: RolePolicyFake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.db = db
        self.policy = policy
        self.caller: Caller | None = ENGINEER
        self._monkeypatch = monkeypatch

        def fake_authenticate(event: Any, config: Any) -> Caller:
            if self.caller is None:
                raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
            auth_module._current_caller.set(self.caller)
            return self.caller

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    def as_caller(self, caller: Caller | None) -> None:
        self.caller = caller

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        full_path = path if path.startswith("/") else f"{BASE}/{path}"
        event = make_api_event(
            method=method,
            path=full_path,
            headers=headers or {},
            body=body,
            query_string=urlencode(query or {}, doseq=True),
        )
        result = router.handler(event, None)
        parsed = json.loads(result["body"]) if result.get("body") else None
        return int(result["statusCode"]), parsed, dict(result["headers"])

    def call_raw(
        self, method: str, path: str, *, query: dict[str, str]
    ) -> dict[str, Any]:
        full_path = path if path.startswith("/") else f"{BASE}/{path}"
        event = make_api_event(
            method=method,
            path=full_path,
            headers={},
            query_string=urlencode(query, doseq=True),
        )
        return dict(router.handler(event, None))


@pytest.fixture
def api(hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[Api]:
    # Powertools' DynamoDBPersistenceLayer builds its client from the boto3
    # session default region (the hub_env moto table is created in us-east-2).
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    # The module-level Powertools Metrics accumulator is shared across handler
    # invocations; disabling it keeps a long test file from tripping the 100
    # EMF-values serialization limit (metrics are not under test here).
    monkeypatch.setenv("POWERTOOLS_METRICS_DISABLED", "true")
    policy = RolePolicyFake()
    deps.set_vp_client(policy)
    yield Api(hub_env["db"], policy, monkeypatch)
    # Clear the process-wide Powertools metric accumulator so the many handler
    # invocations here do not reach the 100-value EMF limit in later tests.
    Metrics().clear_metrics()


# --------------------------------------------------------------------------
# Helpers / seeders
# --------------------------------------------------------------------------


def _seed_acme(db: Any) -> None:
    """Seed the registered system the adapters bind to."""
    seed_system(
        db,
        system_id="acme-fulfillment",
        base_url="https://acme-fulfillment.test",
        operations=[
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/provision",
                "completion": "sync",
            },
            {
                "name": "activateService",
                "method": "POST",
                "path": "/activate",
                "completion": "callback",
            },
        ],
    )


def _idem(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid.uuid4())}


def _post_capability(
    api: Api,
    name: str = "provisionDevice",
    *,
    description: str | None = None,
    key: str | None = None,
    extra: dict[str, Any] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    body: dict[str, Any] = {"name": name}
    if description is not None:
        body["description"] = description
    if extra:
        body.update(extra)
    return api.call("POST", "capability", body, headers=_idem(key))


def _register_capability(api: Api, name: str = "provisionDevice") -> dict[str, Any]:
    status, body, _ = _post_capability(api, name)
    assert status == 201, body
    return body  # type: ignore[no-any-return]


def _post_adapter(
    api: Api,
    *,
    capability: str = "provisionDevice",
    system_id: str = "acme-fulfillment",
    operation: str = "provisionDevice",
    key: str | None = None,
    extra: dict[str, Any] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    body: dict[str, Any] = {
        "capability": capability,
        "systemId": system_id,
        "operation": operation,
    }
    if extra:
        body.update(extra)
    return api.call("POST", "capabilityAdapter", body, headers=_idem(key))


def _register_adapter(
    api: Api,
    *,
    capability: str = "provisionDevice",
    system_id: str = "acme-fulfillment",
    operation: str = "provisionDevice",
) -> dict[str, Any]:
    status, body, _ = _post_adapter(
        api,
        capability=capability,
        system_id=system_id,
        operation=operation,
    )
    assert status == 201, body
    return body  # type: ignore[no-any-return]


def _post_route(
    api: Api,
    *,
    capability: str = "provisionDevice",
    adapter_id: str = "",
    conditions: dict[str, str] | None = None,
    priority: int = 10,
    effective_from: str = "2026-12-01T00:00:00Z",
    effective_to: str | None = None,
    key: str | None = None,
    extra: dict[str, Any] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    body: dict[str, Any] = {
        "capability": capability,
        "conditions": conditions if conditions is not None else {},
        "priority": priority,
        "adapterId": adapter_id,
        "effectiveFrom": effective_from,
    }
    if effective_to is not None:
        body["effectiveTo"] = effective_to
    if extra:
        body.update(extra)
    return api.call("POST", "capabilityRoute", body, headers=_idem(key))


def _register_route(
    api: Api,
    *,
    capability: str = "provisionDevice",
    adapter_id: str = "",
    conditions: dict[str, str] | None = None,
    priority: int = 10,
    effective_from: str = "2026-12-01T00:00:00Z",
    effective_to: str | None = None,
) -> dict[str, Any]:
    status, body, _ = _post_route(
        api,
        capability=capability,
        adapter_id=adapter_id,
        conditions=conditions,
        priority=priority,
        effective_from=effective_from,
        effective_to=effective_to,
    )
    assert status == 201, body
    return body  # type: ignore[no-any-return]


def _seed_routed(api: Api) -> dict[str, Any]:
    """Capability provisionDevice + adapter + one route on the seeded system."""
    _seed_acme(api.db)
    capability = _register_capability(api, "provisionDevice")
    adapter = _register_adapter(api)
    route = _register_route(
        api,
        capability="provisionDevice",
        adapter_id=adapter["id"],
        conditions={"vendor": "ACME", "region": "US"},
        priority=10,
    )
    return {"capability": capability, "adapter": adapter, "route": route}


def _assert_tmf_error(
    body: Any,
    status: int,
    reason: str | None = None,
    *needles: str,
) -> None:
    assert isinstance(body, dict)
    assert body["code"] == str(status)
    assert body["reason"]
    assert body["status"] == str(status)
    if reason is not None:
        assert body["reason"] == reason
    for needle in needles:
        assert needle in (body.get("message") or ""), (needle, body.get("message"))


def _no_rows(api: Api) -> None:
    assert api.db.tables["hub_capability"] == {}
    assert api.db.tables["hub_capability_adapter"] == {}
    assert api.db.tables["hub_capability_route"] == {}
    assert api.db.tables["hub_capability_route_version"] == {}
    assert api.db.tables["hub_outbox"] == {}


# --------------------------------------------------------------------------
# 401 / 403 / 503 matrix across every new route
# --------------------------------------------------------------------------

#: The 12 new operations with a representative request.
_ROUTE_MATRIX: list[tuple[str, str, Any, Any, dict[str, str] | None]] = [
    ("GET", f"{BASE}/capability", None, None, None),
    ("POST", f"{BASE}/capability", {"name": "activateService"}, None, _idem("m1")),
    ("GET", f"{BASE}/capability/{MISSING_ID}", None, None, None),
    ("GET", f"{BASE}/capabilityAdapter", None, None, None),
    (
        "POST",
        f"{BASE}/capabilityAdapter",
        {
            "capability": "activateService",
            "systemId": "acme-fulfillment",
            "operation": "activateService",
        },
        None,
        _idem("m2"),
    ),
    ("GET", f"{BASE}/capabilityAdapter/{MISSING_ID}", None, None, None),
    ("GET", f"{BASE}/capabilityRoute", None, None, None),
    (
        "POST",
        f"{BASE}/capabilityRoute",
        {
            "capability": "activateService",
            "conditions": {},
            "priority": 10,
            "adapterId": MISSING_ID,
            "effectiveFrom": "2026-12-01T00:00:00Z",
        },
        None,
        _idem("m3"),
    ),
    ("GET", f"{BASE}/capabilityRoute/{MISSING_ID}", None, None, None),
    ("PATCH", f"{BASE}/capabilityRoute/{MISSING_ID}", {"priority": 20}, None, None),
    ("GET", f"{BASE}/capabilityRoute/{MISSING_ID}/versions", None, None, None),
    (
        "GET",
        f"{BASE}/capabilityResolution",
        None,
        None,
        {"capability": "activateService"},
    ),
]


@pytest.mark.parametrize(("method", "path", "body", "query", "headers"), _ROUTE_MATRIX)
def test_every_new_route_requires_a_valid_token(
    api: Api,
    method: str,
    path: str,
    body: Any,
    query: dict[str, str] | None,
    headers: dict[str, str] | None,
) -> None:
    """Spec: no valid token → 401 TMF-shaped on every new route, nothing changed."""
    api.as_caller(None)
    status, err, _ = api.call(method, path, body, query=query, headers=headers)
    assert status == 401
    _assert_tmf_error(err, 401)
    assert api.policy.calls == []  # authentication runs before authorization
    _no_rows(api)


@pytest.mark.parametrize(("method", "path", "body", "query", "headers"), _ROUTE_MATRIX)
def test_customer_project_manager_is_forbidden_on_every_new_route(
    api: Api,
    method: str,
    path: str,
    body: Any,
    query: dict[str, str] | None,
    headers: dict[str, str] | None,
) -> None:
    """Spec: a CPM (or any caller lacking the action) → 403 TMF-shaped, nothing
    changed; authorization runs before any body/query validation or load."""
    _seed_acme(api.db)
    api.as_caller(CPM)
    status, err, _ = api.call(method, path, body, query=query, headers=headers)
    assert status == 403
    _assert_tmf_error(err, 403, "Forbidden")
    _no_rows(api)


@pytest.mark.parametrize(("method", "path", "body", "query", "headers"), _ROUTE_MATRIX)
def test_policy_force_fail_returns_503_with_failed_audit(
    api: Api,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: Any,
    query: dict[str, str] | None,
    headers: dict[str, str] | None,
) -> None:
    """Test-only toggle → fail-closed 503 ``PolicyServiceUnavailable`` audited."""
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    api.as_caller(ENGINEER)
    status, err, _ = api.call(method, path, body, query=query, headers=headers)
    assert status == 503
    _assert_tmf_error(err, 503, "PolicyServiceUnavailable")
    audit = list(api.db.tables["identity_audit_entry"].values())
    assert len(audit) == 1
    assert audit[0]["actor"] == "eng-1"
    assert audit[0]["action"] == "request.unavailable"
    assert audit[0]["outcome"] == "failed"
    assert len(audit[0]["target"]) <= len("Capability:") + 64
    _no_rows(api)


def test_vp_outage_fails_closed_with_failed_audit(api: Api) -> None:
    """A raising VP client → 503 + ``failed`` audit, never access."""
    api.as_caller(ENGINEER)
    api.policy.unavailable = True
    status, err, _ = api.call(
        "POST", "capability", {"name": "activateService"}, headers=_idem("vp-down")
    )
    assert status == 503
    _assert_tmf_error(err, 503, "PolicyServiceUnavailable")
    audit = list(api.db.tables["identity_audit_entry"].values())
    assert len(audit) == 1
    assert audit[0]["actor"] == "eng-1"
    assert audit[0]["outcome"] == "failed"
    assert audit[0]["action"] == "request.unavailable"
    assert audit[0]["target"] == "Capability"
    _no_rows(api)


def test_denied_write_is_audited_with_the_verified_actor(api: Api) -> None:
    """Spec: deny → 403 + ``identity_audit_entry`` naming the verified actor."""
    api.as_caller(CPM)
    status, err, _ = api.call(
        "POST", "capability", {"name": "activateService"}, headers=_idem("denied")
    )
    assert status == 403
    _assert_tmf_error(err, 403, "Forbidden")
    audit = list(api.db.tables["identity_audit_entry"].values())
    assert len(audit) == 1
    row = audit[0]
    assert row["actor"] == "pm-1"
    assert row["actor_kind"] == "user"
    assert row["action"] == "request.denied"
    assert row["outcome"] == "denied"
    assert row["target"] == "Capability"
    assert row["correlation_id"]
    _no_rows(api)


# --------------------------------------------------------------------------
# Cedar call sites (action + resource entity strings)
# --------------------------------------------------------------------------


def test_cedar_action_and_resource_strings_for_every_route(api: Api) -> None:
    """Cedar action/resource strings match the schema (§10.2/§10.3)."""
    setup = _seed_routed(api)
    capability_id = setup["capability"]["id"]
    adapter_id = setup["adapter"]["id"]
    route_id = setup["route"]["id"]
    api.policy.calls.clear()

    calls: list[tuple[str, str, Any, dict[str, str] | None, dict[str, str] | None]] = [
        ("GET", "capability", None, None, None),
        (
            "POST",
            "capability",
            {"name": "activateService"},
            None,
            _idem("cedar-1"),
        ),
        ("GET", f"capability/{capability_id}", None, None, None),
        ("GET", "capabilityAdapter", None, None, None),
        (
            "POST",
            "capabilityAdapter",
            {
                "capability": "provisionDevice",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
            None,
            _idem("cedar-2"),
        ),
        ("GET", f"capabilityAdapter/{adapter_id}", None, None, None),
        ("GET", "capabilityRoute", None, None, None),
        (
            "POST",
            "capabilityRoute",
            {
                "capability": "provisionDevice",
                "conditions": {},
                "priority": 99,
                "adapterId": adapter_id,
                "effectiveFrom": "2026-12-01T00:00:00Z",
            },
            None,
            _idem("cedar-3"),
        ),
        ("GET", f"capabilityRoute/{route_id}", None, None, None),
        ("PATCH", f"capabilityRoute/{route_id}", {"priority": 11}, None, None),
        ("GET", f"capabilityRoute/{route_id}/versions", None, None, None),
        (
            "GET",
            "capabilityResolution",
            None,
            {"capability": "provisionDevice"},
            None,
        ),
    ]
    expected = [
        (ACTION_VIEW, "Capability", "collection"),
        (ACTION_MANAGE, "Capability", "collection"),
        (ACTION_VIEW, "Capability", capability_id.lower()),
        (ACTION_VIEW, "CapabilityAdapter", "collection"),
        (ACTION_MANAGE, "CapabilityAdapter", "collection"),
        (ACTION_VIEW, "CapabilityAdapter", adapter_id.lower()),
        (ACTION_VIEW, "CapabilityRoute", "collection"),
        (ACTION_MANAGE, "CapabilityRoute", "collection"),
        (ACTION_VIEW, "CapabilityRoute", route_id.lower()),
        (ACTION_MANAGE, "CapabilityRoute", route_id.lower()),
        (ACTION_VIEW, "CapabilityRoute", route_id.lower()),
        (ACTION_RESOLVE, "Capability", "collection"),
    ]
    for (method, path, body, query, headers), (
        action,
        resource,
        entity_id,
    ) in zip(calls, expected, strict=True):
        status, out, _ = api.call(method, path, body, query=query, headers=headers)
        assert status < 400, (method, path, status, out)
        call = api.policy.calls[-1]
        assert call["action"]["actionId"] == action
        assert call["action"]["actionType"] == "GalaxyIdentity::Action"
        assert call["resource"]["entityType"] == resource
        assert call["resource"]["entityId"] == entity_id


# --------------------------------------------------------------------------
# 201 / 200 happy path
# --------------------------------------------------------------------------


def test_register_capability_201_and_read_it_by_id_and_collection(api: Api) -> None:
    """Spec: register a capability → 201 + Location; read by id + collection."""
    status, created, headers = _post_capability(
        api, "activateService", description="Activate a service at a site"
    )
    assert status == 201
    assert uuid.UUID(created["id"])
    assert created["href"] == f"{BASE}/capability/{created['id']}"
    assert headers["location"] == created["href"]
    assert created["@type"] == "Capability"
    assert created["name"] == "activateService"
    assert created["description"] == "Activate a service at a site"
    assert created["createdAt"] and created["updatedAt"]

    status, one, _ = api.call("GET", f"capability/{created['id']}")
    assert status == 200
    assert one == created

    status, page, _ = api.call("GET", "capability")
    assert status == 200
    assert [item["id"] for item in page["capability"]] == [created["id"]]


def test_create_adapter_201_and_read_it(api: Api) -> None:
    """Spec: adapter binds a capability to a registered system operation."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    status, created, headers = _post_adapter(api)
    assert status == 201
    assert uuid.UUID(created["id"])
    assert created["@type"] == "CapabilityAdapter"
    assert created["capability"] == "provisionDevice"
    assert created["systemId"] == "acme-fulfillment"
    assert created["operation"] == "provisionDevice"
    assert headers["location"] == created["href"]

    status, one, _ = api.call("GET", f"capabilityAdapter/{created['id']}")
    assert status == 200
    assert one == created

    status, page, _ = api.call(
        "GET", "capabilityAdapter", query={"capability": "provisionDevice"}
    )
    assert status == 200
    assert [item["id"] for item in page["capabilityAdapter"]] == [created["id"]]


def test_route_create_read_patch_and_versions(api: Api) -> None:
    """Spec: effective-dated rule; patch appends v2 while v1 stays readable;
    the audit trail carries actor and changed fields."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    adapter = _register_adapter(api)
    status, created, headers = _post_route(
        api,
        capability="provisionDevice",
        adapter_id=adapter["id"],
        conditions={"vendor": "ACME", "region": "US"},
        priority=10,
    )
    assert status == 201
    assert headers["location"] == created["href"]
    assert created["@type"] == "CapabilityRoute"
    assert created["capability"] == "provisionDevice"
    assert created["conditions"] == {"vendor": "ACME", "region": "US"}
    assert created["priority"] == 10
    assert created["adapterId"] == adapter["id"]
    assert created["effectiveFrom"] == "2026-12-01T00:00:00Z"
    assert created["effectiveTo"] is None
    assert created["version"] == 1

    status, one, _ = api.call("GET", f"capabilityRoute/{created['id']}")
    assert status == 200 and one == created

    # Patch adds the effective end and records version 2.
    status, patched, _ = api.call(
        "PATCH",
        f"capabilityRoute/{created['id']}",
        {"effectiveTo": "2027-01-01T00:00:00Z"},
    )
    assert status == 200
    assert patched["version"] == 2
    assert patched["effectiveTo"] == "2027-01-01T00:00:00Z"
    assert patched["capability"] == "provisionDevice"
    assert patched["id"] == created["id"]

    status, history, headers = api.call(
        "GET", f"capabilityRoute/{created['id']}/versions"
    )
    assert status == 200
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "2"
    versions = history["capabilityRouteVersion"]
    assert [v["version"] for v in versions] == [2, 1]
    v2, v1 = versions
    assert v2["action"] == "updated"
    assert v2["actor"] == "eng-1"
    assert v2["changedFields"] == ["effectiveTo"]
    assert v1["action"] == "created"
    assert v1["actor"] == "eng-1"
    assert sorted(v1["changedFields"]) == [
        "adapterId",
        "capability",
        "conditions",
        "effectiveFrom",
        "priority",
    ]
    assert v1["snapshot"]["effectiveTo"] is None
    assert v1["snapshot"]["conditions"] == {"vendor": "ACME", "region": "US"}
    assert v2["snapshot"]["effectiveTo"] == "2027-01-01T00:00:00Z"

    # A no-op patch returns the current rule and writes no new version.
    status, noop, _ = api.call(
        "PATCH", f"capabilityRoute/{created['id']}", {"priority": 10}
    )
    assert status == 200
    assert noop["version"] == 2
    status, history, headers = api.call(
        "GET", f"capabilityRoute/{created['id']}/versions"
    )
    assert status == 200 and headers["x-total-count"] == "2"


def test_route_collection_is_filterable_and_paginated(api: Api) -> None:
    """Spec: routing rule collection filterable by capability + paging headers."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    _register_capability(api, "activateService")
    provision = _register_adapter(api, capability="provisionDevice")
    activate = _register_adapter(
        api, capability="activateService", operation="activateService"
    )
    r1 = _register_route(
        api, capability="provisionDevice", adapter_id=provision["id"], priority=10
    )
    r2 = _register_route(
        api, capability="activateService", adapter_id=activate["id"], priority=10
    )
    status, page, headers = api.call(
        "GET",
        "capabilityRoute",
        query={"capability": "provisionDevice", "offset": "0", "limit": "10"},
    )
    assert status == 200
    assert headers["x-total-count"] == "1"
    assert headers["x-result-count"] == "1"
    assert [item["id"] for item in page["capabilityRoute"]] == [r1["id"]]
    assert r2["id"] not in [item["id"] for item in page["capabilityRoute"]]

    # An unregistered but valid capability filter yields an empty page.
    status, empty, headers = api.call(
        "GET", "capabilityRoute", query={"capability": "neverRegistered"}
    )
    assert status == 200
    assert empty["capabilityRoute"] == []
    assert headers["x-total-count"] == "0"
    assert headers["x-result-count"] == "0"


def test_capability_collection_paging_headers(api: Api) -> None:
    """Spec: collection retrieval is paginated with totals."""
    for name in ("alpha", "beta", "gamma"):
        _register_capability(api, name)
    status, page, headers = api.call(
        "GET", "capability", query={"offset": "0", "limit": "2"}
    )
    assert status == 200
    assert len(page["capability"]) == 2
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "2"
    assert [item["name"] for item in page["capability"]] == ["alpha", "beta"]


def test_fields_allow_lists_keep_identity_fields_and_reject_unknown(api: Api) -> None:
    """TMF630 ``fields=`` allow-lists: identity kept; unknown/nested are 400."""
    setup = _seed_routed(api)
    cap_id = setup["capability"]["id"]
    adapter_id = setup["adapter"]["id"]
    route_id = setup["route"]["id"]

    status, selected, _ = api.call(
        "GET", f"capability/{cap_id}", query={"fields": "name"}
    )
    assert status == 200
    assert set(selected) == {"id", "href", "@type", "name"}

    status, selected, _ = api.call(
        "GET",
        "capabilityAdapter",
        query={"fields": "capability"},
    )
    assert status == 200
    assert set(selected["capabilityAdapter"][0]) == {
        "id",
        "href",
        "@type",
        "capability",
    }

    status, selected, _ = api.call(
        "GET", f"capabilityRoute/{route_id}", query={"fields": "priority,effectiveTo"}
    )
    assert status == 200
    assert set(selected) == {
        "id",
        "href",
        "@type",
        "priority",
        "effectiveTo",
    }

    status, history, _ = api.call(
        "GET",
        f"capabilityRoute/{route_id}/versions",
        query={"fields": "actor,changedFields"},
    )
    assert status == 200
    assert set(history["capabilityRouteVersion"][0]) == {
        "routeId",
        "version",
        "actor",
        "changedFields",
    }

    for path in (
        f"capability/{cap_id}",
        f"capabilityAdapter/{adapter_id}",
        f"capabilityRoute/{route_id}",
        f"capabilityRoute/{route_id}/versions",
    ):
        status, err, _ = api.call("GET", path, query={"fields": "bogus"})
        assert status == 400
        _assert_tmf_error(err, 400, "InvalidInput", "bogus")
        status, err, _ = api.call("GET", path, query={"fields": "a.b"})
        assert status == 400
        _assert_tmf_error(err, 400, "InvalidInput")


# --------------------------------------------------------------------------
# 400 validation matrix
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"name": "Activate Service"},
        {"name": ""},
        {"name": "a" * 65},
        {"name": "activateService", "bogus": 1},
        {"name": "activateService", "id": "caller-chosen"},
        {"name": "activateService", "createdAt": "2026-01-01T00:00:00Z"},
        {"name": "activateService", "description": "x" * 2001},
        {},
    ],
)
def test_invalid_capability_create_is_400_and_stores_nothing(
    api: Api, body: dict[str, Any]
) -> None:
    status, err, _ = api.call("POST", "capability", body, headers=_idem())
    assert status == 400
    _assert_tmf_error(err, 400, "InvalidInput")
    _no_rows(api)


def test_invalid_capability_name_names_the_value(api: Api) -> None:
    """Spec: invalid name → 400 naming the value, no entry created."""
    status, err, _ = api.call(
        "POST",
        "capability",
        {"name": "Activate Service"},
        headers=_idem("bad-name"),
    )
    assert status == 400
    _assert_tmf_error(err, 400, "InvalidInput", "Activate Service")
    _no_rows(api)


@pytest.mark.parametrize(
    ("body", "reason", "needles"),
    [
        (
            {
                "capability": "teleportCustomer",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
            "UnknownReference",
            ("teleportCustomer",),
        ),
        (
            {
                "capability": "provisionDevice",
                "systemId": "ghost-system",
                "operation": "provisionDevice",
            },
            "UnknownReference",
            ("ghost-system",),
        ),
        (
            {
                "capability": "provisionDevice",
                "systemId": "acme-fulfillment",
                "operation": "notDeclared",
            },
            "UnknownReference",
            ("notDeclared", "acme-fulfillment"),
        ),
        (
            {
                "capability": "provisionDevice",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
                "id": "caller-chosen",
            },
            "InvalidInput",
            ("id",),
        ),
        (
            {
                "capability": "Activate Service",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
            "InvalidInput",
            ("Activate Service",),
        ),
        ({"capability": "provisionDevice"}, "InvalidInput", ("systemId",)),
    ],
)
def test_invalid_adapter_create_is_400_and_stores_nothing(
    api: Api, body: dict[str, Any], reason: str, needles: tuple[str, ...]
) -> None:
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    status, err, _ = api.call(
        "POST", "capabilityAdapter", body, headers=_idem("bad-adapter")
    )
    assert status == 400
    _assert_tmf_error(err, 400, reason, *needles)
    assert api.db.tables["hub_capability_adapter"] == {}
    assert api.db.tables["hub_outbox"] == {}


@pytest.mark.parametrize(
    ("overrides", "reason", "needles"),
    [
        ({"conditions": {"country": "US"}}, "InvalidInput", ("country",)),
        ({"conditions": {"vendor": ""}}, "InvalidInput", ("vendor",)),
        ({"conditions": {"vendor": 123}}, "InvalidInput", ("vendor",)),
        ({"conditions": {"vendor": "x" * 257}}, "InvalidInput", ("vendor",)),
        ({"priority": 0}, "InvalidInput", ("priority",)),
        ({"priority": 1.5}, "InvalidInput", ("priority",)),
        ({"effectiveFrom": "tomorrow"}, "InvalidInput", ("effectiveFrom",)),
        ({"effectiveTo": "tomorrow"}, "InvalidInput", ("effectiveTo",)),
        (
            {
                "effectiveFrom": "2026-12-01T00:00:00Z",
                "effectiveTo": "2026-11-01T00:00:00Z",
            },
            "InvalidInput",
            ("effectiveTo",),
        ),
        ({"capability": "teleportCustomer"}, "UnknownReference", ("teleportCustomer",)),
        ({"capability": "Activate Service"}, "InvalidInput", ("Activate Service",)),
        ({"adapterId": str(uuid.uuid4())}, "UnknownReference", ("adapterId",)),
        ({"version": 1}, "InvalidInput", ("version",)),
    ],
)
def test_invalid_route_create_is_400_and_stores_nothing(
    api: Api,
    overrides: dict[str, Any],
    reason: str,
    needles: tuple[str, ...],
) -> None:
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    adapter = _register_adapter(api)
    body: dict[str, Any] = {
        "capability": "provisionDevice",
        "conditions": {"vendor": "ACME"},
        "priority": 10,
        "adapterId": adapter["id"],
        "effectiveFrom": "2026-12-01T00:00:00Z",
    }
    body.update(overrides)
    status, err, _ = api.call(
        "POST", "capabilityRoute", body, headers=_idem("bad-route")
    )
    assert status == 400
    _assert_tmf_error(err, 400, reason, *needles)
    assert api.db.tables["hub_capability_route"] == {}
    assert api.db.tables["hub_capability_route_version"] == {}
    assert api.db.tables["hub_outbox"] == {}


def test_route_adapter_of_another_capability_is_rejected_400(api: Api) -> None:
    """Spec: adapter of another capability → 400 naming both values."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    _register_capability(api, "activateService")
    activate_adapter = _register_adapter(
        api, capability="activateService", operation="activateService"
    )
    status, err, _ = api.call(
        "POST",
        "capabilityRoute",
        {
            "capability": "provisionDevice",
            "conditions": {},
            "priority": 10,
            "adapterId": activate_adapter["id"],
            "effectiveFrom": "2026-12-01T00:00:00Z",
        },
        headers=_idem("cross-capability"),
    )
    assert status == 400
    _assert_tmf_error(
        err, 400, "UnknownReference", "provisionDevice", activate_adapter["id"]
    )
    assert api.db.tables["hub_capability_route"] == {}
    assert api.db.tables["hub_outbox"] == {}


def test_route_patch_closed_allow_list_and_capability_immutable(api: Api) -> None:
    """Spec: patching capability is refused 400 naming it; unknown key and
    null are rejected; the rule stays unchanged with no new version."""
    setup = _seed_routed(api)
    route_id = setup["route"]["id"]
    for patch, field in (
        ({"capability": "activateService"}, "capability"),
        ({"bogus": 1}, "bogus"),
        ({"priority": None}, "priority"),
        ({"effectiveTo": None}, "effectiveTo"),
    ):
        status, err, _ = api.call("PATCH", f"capabilityRoute/{route_id}", patch)
        assert status == 400
        _assert_tmf_error(err, 400, "InvalidInput", field)
    status, current, _ = api.call("GET", f"capabilityRoute/{route_id}")
    assert status == 200
    assert current["version"] == 1
    assert current["capability"] == "provisionDevice"
    assert api.db.tables["hub_outbox"] == {}


@pytest.mark.parametrize(
    ("query", "needle"),
    [
        ({"capability": "Activate Service"}, "capability"),
        ({"capability": "activateService", "instant": "tomorrow"}, "instant"),
        ({"capability": "activateService", "vendor": ""}, "vendor"),
        ({"capability": "activateService", "vendor": "x" * 257}, "vendor"),
        ({"capability": "activateService", "country": "US"}, "country"),
        ({"vendor": "ACME"}, "capability"),
    ],
)
def test_invalid_resolution_query_is_400_for_an_authorized_caller(
    api: Api, query: dict[str, str], needle: str
) -> None:
    """Spec: malformed resolution query → 400 TMF-shaped naming the field;
    side-effect-free (no audit, no writes, no outbox)."""
    api.as_caller(ENGINEER)
    status, err, _ = api.call("GET", "capabilityResolution", query=query)
    assert status == 400
    _assert_tmf_error(err, 400, "InvalidInput", needle)
    assert api.db.tables["identity_audit_entry"] == {}
    _no_rows(api)


@pytest.mark.parametrize(
    ("path", "query"),
    [
        ("capabilityAdapter", {"capability": "Activate Service"}),
        ("capabilityRoute", {"capability": "bad-name"}),
        ("capability", {"limit": "1001"}),
        ("capability", {"limit": "0"}),
        ("capability", {"offset": "-1"}),
        ("capabilityAdapter", {"limit": "not-an-int"}),
    ],
)
def test_out_of_contract_collection_query_is_400(
    api: Api, path: str, query: dict[str, str]
) -> None:
    status, err, _ = api.call("GET", path, query=query)
    assert status == 400
    _assert_tmf_error(err, 400, "InvalidInput")


# --------------------------------------------------------------------------
# 404 / 409 matrix
# --------------------------------------------------------------------------


def test_unknown_or_malformed_ids_are_tmf_404(api: Api) -> None:
    """Spec: unknown capability/adapter/route id and malformed id → 404."""
    _seed_routed(api)
    unknown = str(uuid.uuid4())
    for path in (
        f"capability/{unknown}",
        "capability/not-a-uuid",
        f"capabilityAdapter/{unknown}",
        "capabilityAdapter/not-a-uuid",
        f"capabilityRoute/{unknown}",
        "capabilityRoute/not-a-uuid",
        f"capabilityRoute/{unknown}/versions",
    ):
        status, err, _ = api.call("GET", path)
        assert status == 404
        _assert_tmf_error(err, 404, "NotFound")
    status, err, _ = api.call("PATCH", f"capabilityRoute/{unknown}", {"priority": 20})
    assert status == 404
    _assert_tmf_error(err, 404, "NotFound")
    assert api.db.tables["hub_outbox"] == {}


def test_unregistered_capability_resolution_is_404(api: Api) -> None:
    """Spec: unregistered capability on resolution → 404 TMF-shaped."""
    api.as_caller(ENGINEER)
    status, err, _ = api.call(
        "GET", "capabilityResolution", query={"capability": "teleportCustomer"}
    )
    assert status == 404
    _assert_tmf_error(err, 404, "NotFound")
    assert api.db.tables["hub_outbox"] == {}
    assert api.db.tables["identity_audit_entry"] == {}


def test_duplicate_capability_name_is_409_naming_it(api: Api) -> None:
    """Spec: duplicate capability name → 409 naming the value; one entry."""
    first = _register_capability(api, "activateService")
    status, err, _ = _post_capability(api, "activateService")
    assert status == 409
    _assert_tmf_error(err, 409, "StateConflict", "activateService")
    assert len(api.db.tables["hub_capability"]) == 1
    assert first["id"] in [
        row["id"] for row in api.db.tables["hub_capability"].values()
    ]
    assert api.db.tables["hub_outbox"] == {}


def test_duplicate_route_priority_is_409_naming_the_conflict(api: Api) -> None:
    """Spec: duplicate priority within a capability → 409 naming the rule."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    adapter = _register_adapter(api)
    first = _register_route(
        api, capability="provisionDevice", adapter_id=adapter["id"], priority=10
    )
    status, err, _ = _post_route(
        api,
        capability="provisionDevice",
        adapter_id=adapter["id"],
        priority=10,
        conditions={"vendor": "BETA"},
    )
    assert status == 409
    _assert_tmf_error(err, 409, "StateConflict", "10", first["id"])
    assert len(api.db.tables["hub_capability_route"]) == 1
    assert len(api.db.tables["hub_capability_route_version"]) == 1
    assert api.db.tables["hub_outbox"] == {}


def test_route_patch_onto_duplicate_priority_is_409_and_unchanged(api: Api) -> None:
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    adapter = _register_adapter(api)
    r1 = _register_route(
        api, capability="provisionDevice", adapter_id=adapter["id"], priority=10
    )
    r2 = _register_route(
        api, capability="provisionDevice", adapter_id=adapter["id"], priority=20
    )
    status, err, _ = api.call("PATCH", f"capabilityRoute/{r2['id']}", {"priority": 10})
    assert status == 409
    _assert_tmf_error(err, 409, "StateConflict", "10", r1["id"])
    status, current, _ = api.call("GET", f"capabilityRoute/{r2['id']}")
    assert status == 200 and current["priority"] == 20 and current["version"] == 1
    status, history, headers = api.call("GET", f"capabilityRoute/{r2['id']}/versions")
    assert status == 200 and headers["x-total-count"] == "1"
    assert len(history["capabilityRouteVersion"]) == 1


# --------------------------------------------------------------------------
# Idempotency on the three creates
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("capability", {"name": "activateService"}),
        (
            "capabilityAdapter",
            {
                "capability": "provisionDevice",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
        ),
        (
            "capabilityRoute",
            {
                "capability": "provisionDevice",
                "conditions": {},
                "priority": 10,
                "adapterId": str(uuid.uuid4()),
                "effectiveFrom": "2026-12-01T00:00:00Z",
            },
        ),
    ],
)
def test_creates_require_an_idempotency_key(
    api: Api, path: str, body: dict[str, Any]
) -> None:
    """Missing ``Idempotency-Key`` → 400 ``MissingIdempotencyKey``; nothing
    stored."""
    if path != "capability":
        _seed_acme(api.db)
        _register_capability(api, "provisionDevice")
    status, err, _ = api.call("POST", path, body)
    assert status == 400
    _assert_tmf_error(err, 400, "MissingIdempotencyKey")
    assert api.db.tables["hub_outbox"] == {}
    if path == "capability":
        assert api.db.tables["hub_capability"] == {}
    elif path == "capabilityAdapter":
        assert api.db.tables["hub_capability_adapter"] == {}
    else:
        assert api.db.tables["hub_capability_route"] == {}
        assert api.db.tables["hub_capability_route_version"] == {}


def test_capability_create_replay_returns_original_201_location_and_body(
    api: Api,
) -> None:
    """Spec: same key → original 201 + Location + body; one row; no second
    authorization call (the replay short-circuits before the core)."""
    body = {"name": "activateService", "description": "Activate"}
    first_status, first, first_headers = api.call(
        "POST", "capability", body, headers=_idem("same-cap")
    )
    assert first_status == 201
    calls_after_first = len(api.policy.calls)

    replay_status, replay, replay_headers = api.call(
        "POST", "capability", body, headers=_idem("same-cap")
    )
    assert replay_status == 201
    assert replay == first
    assert replay_headers["location"] == first_headers["location"] == first["href"]
    assert len(api.db.tables["hub_capability"]) == 1
    assert len(api.policy.calls) == calls_after_first
    assert api.db.tables["hub_outbox"] == {}


def test_adapter_create_replay_and_different_keys(api: Api) -> None:
    """Spec: same key returns adapter ca-1 and one row; different keys create
    two distinct adapters."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    body = {
        "capability": "provisionDevice",
        "systemId": "acme-fulfillment",
        "operation": "provisionDevice",
    }
    status, first, headers = api.call(
        "POST", "capabilityAdapter", body, headers=_idem("key-1")
    )
    assert status == 201
    replay_status, replay, replay_headers = api.call(
        "POST", "capabilityAdapter", body, headers=_idem("key-1")
    )
    assert replay_status == 201
    assert replay["id"] == first["id"]
    assert replay_headers["location"] == headers["location"] == first["href"]
    assert len(api.db.tables["hub_capability_adapter"]) == 1

    status, second, _ = api.call(
        "POST", "capabilityAdapter", body, headers=_idem("key-2")
    )
    assert status == 201
    assert second["id"] != first["id"]
    assert len(api.db.tables["hub_capability_adapter"]) == 2


def test_route_create_replay_returns_original_and_one_version(api: Api) -> None:
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    adapter = _register_adapter(api)
    body = {
        "capability": "provisionDevice",
        "conditions": {"vendor": "ACME"},
        "priority": 10,
        "adapterId": adapter["id"],
        "effectiveFrom": "2026-12-01T00:00:00Z",
    }
    status, first, headers = api.call(
        "POST", "capabilityRoute", body, headers=_idem("route-replay")
    )
    assert status == 201
    replay_status, replay, replay_headers = api.call(
        "POST", "capabilityRoute", body, headers=_idem("route-replay")
    )
    assert replay_status == 201
    assert replay["id"] == first["id"]
    assert replay_headers["location"] == headers["location"] == first["href"]
    assert len(api.db.tables["hub_capability_route"]) == 1
    assert len(api.db.tables["hub_capability_route_version"]) == 1


def test_a_failed_create_does_not_consume_the_idempotency_key(api: Api) -> None:
    """A rejected command deletes its in-progress record so the client can fix
    and retry with the same key."""
    status, err, _ = api.call(
        "POST", "capability", {"name": "Activate Service"}, headers=_idem("fix-me")
    )
    assert status == 400
    _assert_tmf_error(err, 400, "InvalidInput")
    assert api.db.tables["hub_capability"] == {}

    status, created, _ = api.call(
        "POST", "capability", {"name": "activateService"}, headers=_idem("fix-me")
    )
    assert status == 201
    assert created["name"] == "activateService"
    assert len(api.db.tables["hub_capability"]) == 1
    assert api.db.tables["hub_outbox"] == {}


def test_a_failed_adapter_create_does_not_consume_the_idempotency_key(
    api: Api,
) -> None:
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    bad = {
        "capability": "teleportCustomer",
        "systemId": "acme-fulfillment",
        "operation": "provisionDevice",
    }
    status, err, _ = api.call(
        "POST", "capabilityAdapter", bad, headers=_idem("adapter-fix-me")
    )
    assert status == 400
    _assert_tmf_error(err, 400, "UnknownReference")
    good = {
        "capability": "provisionDevice",
        "systemId": "acme-fulfillment",
        "operation": "provisionDevice",
    }
    status, _created, _ = api.call(
        "POST", "capabilityAdapter", good, headers=_idem("adapter-fix-me")
    )
    assert status == 201
    assert len(api.db.tables["hub_capability_adapter"]) == 1


def test_idempotency_key_is_principal_scoped(api: Api) -> None:
    """The same key presented by a different verified principal is independent
    (a replay from another caller never returns or mutates the first record)."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    body = {
        "capability": "provisionDevice",
        "systemId": "acme-fulfillment",
        "operation": "provisionDevice",
    }
    status, first, _ = api.call(
        "POST", "capabilityAdapter", body, headers=_idem("shared-key")
    )
    assert status == 201
    api.as_caller(ADMIN)
    status, second, _ = api.call(
        "POST", "capabilityAdapter", body, headers=_idem("shared-key")
    )
    assert status == 201
    assert second["id"] != first["id"]
    assert len(api.db.tables["hub_capability_adapter"]) == 2


# --------------------------------------------------------------------------
# Negative method/route matrix (V-1) + no delete SQL
# --------------------------------------------------------------------------


def test_no_delete_or_patch_routes_for_capability_and_adapter(api: Api) -> None:
    """V-1: capability/adapter are immutable resources — DELETE/PATCH and any
    other unmapped method return a TMF 404, write nothing and emit nothing."""
    _seed_routed(api)
    unknown = str(uuid.uuid4())
    negative: list[tuple[str, str]] = [
        ("DELETE", f"{BASE}/capability"),
        ("PATCH", f"{BASE}/capability"),
        ("PUT", f"{BASE}/capability"),
        ("DELETE", f"{BASE}/capability/{unknown}"),
        ("PATCH", f"{BASE}/capability/{unknown}"),
        ("POST", f"{BASE}/capability/{unknown}"),
        ("DELETE", f"{BASE}/capabilityAdapter"),
        ("PATCH", f"{BASE}/capabilityAdapter"),
        ("PUT", f"{BASE}/capabilityAdapter"),
        ("DELETE", f"{BASE}/capabilityAdapter/{unknown}"),
        ("PATCH", f"{BASE}/capabilityAdapter/{unknown}"),
        ("DELETE", f"{BASE}/capabilityRoute"),
        ("DELETE", f"{BASE}/capabilityRoute/{unknown}"),
        ("PUT", f"{BASE}/capabilityRoute/{unknown}"),
        ("POST", f"{BASE}/capabilityRoute/{unknown}"),
        ("POST", f"{BASE}/capabilityRoute/{unknown}/versions"),
        ("DELETE", f"{BASE}/capabilityRoute/{unknown}/versions"),
        ("POST", f"{BASE}/capabilityResolution"),
        ("GET", f"{BASE}/capabilityResolution/{unknown}"),
    ]
    before_rows = sum(len(table) for table in api.db.tables.values())
    executed_before = len(api.db.executed)
    for method, path in negative:
        assert router._match_handler(path, method) is None
        response = router.handler(
            make_api_event(method=method, path=path, headers={}, body={}), None
        )
        assert response["statusCode"] == 404
        err = json.loads(response["body"])
        _assert_tmf_error(err, 404, "NotFound")
    after_rows = sum(len(table) for table in api.db.tables.values())
    assert after_rows == before_rows
    assert api.db.tables["hub_outbox"] == {}
    assert len(api.db.executed) == executed_before


def test_repository_has_no_delete_sql_for_capability_or_adapter() -> None:
    """The negative matrix is backed by the absence of delete/update SQL for
    capability and adapter (only route heads are updated)."""
    source = inspect.getsource(repository)
    assert re.search(r"DELETE\s+FROM", source) is None
    assert re.search(r"UPDATE\s+hub_capability\b", source) is None
    assert re.search(r"UPDATE\s+hub_capability_adapter\b", source) is None
    # Route heads are the only mutable capability-routing table.
    assert re.search(r"UPDATE\s+hub_capability_route\b", source) is not None


# --------------------------------------------------------------------------
# Resolution over HTTP (spec scenarios)
# --------------------------------------------------------------------------


def _seed_activate_routes(api: Api) -> tuple[dict[str, Any], dict[str, Any]]:
    """Two effective rules for activateService: priority 5 ACME+US wins over
    priority 20 region-only."""
    _seed_acme(api.db)
    _register_capability(api, "activateService")
    acme = _register_adapter(
        api, capability="activateService", operation="activateService"
    )
    shared = _register_adapter(
        api, capability="activateService", operation="activateService"
    )
    specific = _register_route(
        api,
        capability="activateService",
        adapter_id=acme["id"],
        conditions={"region": "US", "vendor": "ACME"},
        priority=5,
        effective_from="2026-01-01T00:00:00Z",
    )
    general = _register_route(
        api,
        capability="activateService",
        adapter_id=shared["id"],
        conditions={"region": "US"},
        priority=20,
        effective_from="2026-01-01T00:00:00Z",
    )
    return specific, general


def test_resolution_returns_the_winning_automated_adapter(api: Api) -> None:
    """Spec: smallest matching priority wins; 200 with adapter/rule/system/
    operation and completion mode; side-effect-free."""
    specific, _general = _seed_activate_routes(api)
    query = {
        "capability": "activateService",
        "vendor": "ACME",
        "region": "US",
        "instant": "2026-12-15T10:00:00Z",
    }
    executed_before = len(api.db.executed)
    status, body, _ = api.call("GET", "capabilityResolution", query=query)
    assert status == 200
    assert body["capability"] == "activateService"
    assert body["instant"] == "2026-12-15T10:00:00Z"
    assert body["resolvedAt"] == body["instant"]
    assert body["adapterKind"] == "automated"
    assert body["adapterId"]
    assert body["routingRuleId"] == specific["id"]
    assert body["routingRuleVersion"] == 1
    assert body["systemId"] == "acme-fulfillment"
    assert body["operation"] == "activateService"
    assert body["completionMode"] == "callback"
    # Side-effect-free: only SELECTs, no writes, no outbox rows.
    new_sql = [sql for sql, _ in api.db.executed[executed_before:]]
    assert new_sql
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in new_sql)
    assert api.db.tables["hub_outbox"] == {}

    # Repetition yields the identical result.
    status, again, _ = api.call("GET", "capabilityResolution", query=query)
    assert status == 200 and again == body


def test_resolution_returns_manual_fallback_with_no_ids(api: Api) -> None:
    """Spec: no matching rule → adapterKind manual with no ids."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    status, body, _ = api.call(
        "GET",
        "capabilityResolution",
        query={"capability": "provisionDevice", "vendor": "GAMMA"},
    )
    assert status == 200
    assert body["capability"] == "provisionDevice"
    assert body["adapterKind"] == "manual"
    assert body["instant"] == body["resolvedAt"]
    for absent in (
        "adapterId",
        "routingRuleId",
        "routingRuleVersion",
        "systemId",
        "operation",
        "completionMode",
    ):
        assert absent not in body
    assert api.db.tables["hub_outbox"] == {}


def test_resolution_respects_the_effective_window(api: Api) -> None:
    """Spec: a scheduled rule takes effect at its effective instant with no
    deploy; the exact ``effectiveTo`` is exclusive."""
    _seed_acme(api.db)
    _register_capability(api, "provisionDevice")
    adapter = _register_adapter(api, capability="provisionDevice")
    _register_route(
        api,
        capability="provisionDevice",
        adapter_id=adapter["id"],
        conditions={"vendor": "BETA"},
        priority=10,
        effective_from="2027-01-01T00:00:00Z",
        effective_to="2028-01-01T00:00:00Z",
    )
    base = {"capability": "provisionDevice", "vendor": "BETA"}
    before = api.call(
        "GET",
        "capabilityResolution",
        query={**base, "instant": "2026-12-31T23:59:59Z"},
    )
    assert before[0] == 200 and before[1]["adapterKind"] == "manual"

    at_start = api.call(
        "GET",
        "capabilityResolution",
        query={**base, "instant": "2027-01-01T00:00:00Z"},
    )
    assert at_start[0] == 200
    assert at_start[1]["adapterKind"] == "automated"
    assert at_start[1]["adapterId"] == adapter["id"]

    at_end = api.call(
        "GET",
        "capabilityResolution",
        query={**base, "instant": "2028-01-01T00:00:00Z"},
    )
    assert at_end[0] == 200 and at_end[1]["adapterKind"] == "manual"


def test_resolution_by_orchestration_m2m_client(api: Api) -> None:
    """Design §10.2: the named-Client policy permits only orchestration's
    client to resolve; it cannot create or read configuration."""
    _seed_acme(api.db)
    _register_capability(api, "activateService")
    api.as_caller(ORCH_M2M)
    status, body, _ = api.call(
        "GET", "capabilityResolution", query={"capability": "activateService"}
    )
    assert status == 200 and body["adapterKind"] == "manual"

    for method, path, payload, headers in (
        ("POST", "capability", {"name": "newCapability"}, _idem("m2m-1")),
        ("GET", "capability", None, None),
        ("GET", "capabilityRoute", None, None),
    ):
        status, err, _ = api.call(method, path, payload, headers=headers)
        assert status == 403
        _assert_tmf_error(err, 403, "Forbidden")

    api.as_caller(OTHER_M2M)
    status, err, _ = api.call(
        "GET", "capabilityResolution", query={"capability": "activateService"}
    )
    assert status == 403
    _assert_tmf_error(err, 403, "Forbidden")
    assert len(api.db.tables["hub_capability"]) == 1
    assert api.db.tables["hub_outbox"] == {}


def test_non_manager_role_is_forbidden_everywhere(api: Api) -> None:
    """orderOperations holds none of the capability-routing actions → 403."""
    api.as_caller(ORDER_OPS)
    for method, path, payload, query, headers in (
        ("GET", "capability", None, None, None),
        ("POST", "capability", {"name": "activateService"}, None, _idem("oo-1")),
        ("GET", "capabilityResolution", None, {"capability": "activateService"}, None),
    ):
        status, err, _ = api.call(method, path, payload, query=query, headers=headers)
        assert status == 403
        _assert_tmf_error(err, 403, "Forbidden")
    _no_rows(api)


def test_admin_rides_the_delivered_blanket(api: Api) -> None:
    """The admin role is allowed by the delivered adminFullAccess policy."""
    api.as_caller(ADMIN)
    status, created, _ = _post_capability(api, "activateService")
    assert status == 201
    status, page, _ = api.call("GET", "capability")
    assert status == 200 and page["capability"][0]["id"] == created["id"]


def test_cpm_cannot_read_existing_capability_configuration(api: Api) -> None:
    """Spec: a caller without hub read authorization gets 403 on collection,
    rule, adapter and resolution reads with no configuration data returned."""
    setup = _seed_routed(api)
    api.as_caller(CPM)
    reads = [
        ("GET", "capability", None),
        ("GET", f"capability/{setup['capability']['id']}", None),
        ("GET", "capabilityAdapter", None),
        ("GET", f"capabilityAdapter/{setup['adapter']['id']}", None),
        ("GET", "capabilityRoute", None),
        ("GET", f"capabilityRoute/{setup['route']['id']}", None),
        (
            "GET",
            f"capabilityRoute/{setup['route']['id']}/versions",
            None,
        ),
        (
            "GET",
            "capabilityResolution",
            {"capability": "provisionDevice"},
        ),
    ]
    for method, path, query in reads:
        status, err, _ = api.call(method, path, query=query)
        assert status == 403
        _assert_tmf_error(err, 403, "Forbidden")
        assert "capability" not in err or err.get("@type") is None
        assert "provisionDevice" not in json.dumps(err)
    assert len(api.db.tables["hub_capability"]) == 1
    assert len(api.db.tables["hub_capability_route"]) == 1


# --------------------------------------------------------------------------
# F-2: resolution authorization never echoes the unvalidated query value
# --------------------------------------------------------------------------


def test_resolution_authorizes_before_validation_and_404(api: Api) -> None:
    """F-2: an unauthorized caller is denied 403 before any existence
    disclosure (404) and no capability lookup runs."""
    api.as_caller(CPM)
    before = len(api.db.executed)
    status, err, _ = api.call(
        "GET",
        "capabilityResolution",
        query={"capability": "teleportCustomer"},
    )
    assert status == 403
    _assert_tmf_error(err, 403, "Forbidden")
    new_sql = [sql for sql, _ in api.db.executed[before:]]
    assert all("hub_capability" not in sql for sql in new_sql)
    call = api.policy.calls[-1]
    assert call["action"]["actionId"] == ACTION_RESOLVE
    assert call["resource"]["entityType"] == "Capability"
    assert call["resource"]["entityId"] == "collection"


def test_resolution_audit_target_is_bounded_to_the_name_pattern(
    api: Api, caplog: pytest.LogCaptureFixture
) -> None:
    """F-2: a crafted or over-long capability query value never reaches the
    Cedar resource id, the audit target or the logs."""
    crafted = "x" * 400 + ";drop table hub_capability"
    api.as_caller(CPM)
    with caplog.at_level(logging.WARNING):
        status, err, _ = api.call(
            "GET",
            "capabilityResolution",
            query={"capability": crafted},
        )
    assert status == 403
    _assert_tmf_error(err, 403, "Forbidden")
    audit = list(api.db.tables["identity_audit_entry"].values())
    assert len(audit) == 1
    target = audit[0]["target"]
    assert target == "Capability"
    assert len(target) <= 64
    assert crafted not in target
    call = api.policy.calls[-1]
    assert call["resource"]["entityId"] == "collection"
    assert crafted not in call["resource"]["entityId"]
    for record in caplog.records:
        assert crafted not in str(getattr(record, "target", ""))
    assert all("hub_capability" not in sql for sql, _ in api.db.executed)
    assert api.db.tables["hub_outbox"] == {}


def test_resolution_malformed_name_is_400_for_an_authorized_caller(
    api: Api,
) -> None:
    """F-2: syntax validation runs after authorization (allowed caller) and
    returns 400 naming the field — no audit entry, no writes."""
    api.as_caller(ENGINEER)
    for name in ("Activate Service", "a" * 65, "activate_service"):
        status, err, _ = api.call(
            "GET", "capabilityResolution", query={"capability": name}
        )
        assert status == 400
        _assert_tmf_error(err, 400, "InvalidInput", "capability")
    assert api.db.tables["identity_audit_entry"] == {}
    _no_rows(api)
    assert api.policy.calls
    assert all(
        call["resource"]["entityId"] == "collection" for call in api.policy.calls
    )


def test_resolution_over_long_path_id_does_not_become_the_audit_target(
    api: Api,
) -> None:
    """Item routes bound the Cedar resource id to the id pattern too, so a
    malformed path segment never becomes an audit target."""
    api.as_caller(CPM)
    crafted = "z" * 400
    status, err, _ = api.call("GET", f"capability/{crafted}")
    assert status == 403
    _assert_tmf_error(err, 403, "Forbidden")
    audit = list(api.db.tables["identity_audit_entry"].values())
    assert audit[0]["target"] == "Capability"
    assert len(audit[0]["target"]) <= 64
    call = api.policy.calls[-1]
    assert call["resource"]["entityId"] == "collection"


# --------------------------------------------------------------------------
# No hub events / outbox for configuration changes
# --------------------------------------------------------------------------


def test_no_hub_events_or_outbox_rows_for_routing_configuration(api: Api) -> None:
    """The hub emits no events for capability/adapter/route configuration and
    resolution writes nothing to the outbox."""
    setup = _seed_routed(api)
    _register_capability(api, "activateService")
    _register_adapter(api, capability="activateService", operation="activateService")
    api.call(
        "PATCH",
        f"capabilityRoute/{setup['route']['id']}",
        {"effectiveTo": "2027-01-01T00:00:00Z"},
    )
    api.call(
        "GET",
        "capabilityResolution",
        query={"capability": "provisionDevice", "vendor": "ACME", "region": "US"},
    )
    assert api.db.tables["hub_outbox"] == {}
    assert not any("INSERT INTO hub_outbox" in sql for sql, _ in api.db.executed)
