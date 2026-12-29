"""Capability routing domain, repository helpers and resolution tests (task 2.2).

Spec scenarios pinned here (integration-hub delta):

- Capability vocabulary is a TMF630-style registry: register/read, invalid
  name naming the value, duplicate name 409, paginated collection, fields=.
- Capability adapters bind a capability to a registered system operation:
  create/read/list, unregistered capability/system/operation 400 naming the
  offending value, unknown adapter id 404.
- Routing rules are effective-dated, context-keyed configuration: create with
  conditions/window, default rule with `{}`, filter by capability + paging.
- Routing rule validation rejects invalid configuration: unknown condition
  attribute, empty/non-string/over-long value, invalid priority, malformed
  window, inverted window, unregistered capability, unknown adapter, adapter
  of another capability (400 naming the value); duplicate priority 409 naming
  the conflicting rule.
- Routing rules are versioned, audited and capability-immutable: create writes
  head + version 1 + actor + changedFields; patch appends version 2 while
  version 1 stays readable, actor/changedFields recorded; capability patch
  refused 400 naming capability; no-op patch creates no version.
- Capability routing resolution is deterministic and context-based: smallest
  priority wins, exact case-sensitive AND match, `{}` default matches all,
  half-open window (exact effectiveFrom inclusive, exact effectiveTo
  exclusive), repetition identical, per-capability manual fallback.
- Capability routing resolution is queryable without side effects: automated
  result (adapterId, routingRuleId, routingRuleVersion, systemId, operation,
  completionMode), manual result with no ids, instant/resolvedAt aliases
  (default now UTC, naive normalized), malformed query 400, unregistered
  capability 404, no writes/outbox rows; completionMode omitted when the
  bound system/operation cannot be loaded.
- Every capability has a generic manual adapter fallback, isolated per
  capability.
- Routing configuration changes take effect by effective date with no deploy.
- Repository helpers use parameterized SQL only with the half-open window
  predicate and ORDER BY priority, against the extended in-memory fake.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from galaxy_common import TmfApiError, TmfErrorKind
from galaxy_common.db import transaction

from integration_hub import repository as repo
from integration_hub import routing
from tests.conftest import seed_system
from tests.fakedb import FakeDSQL, FakeProvider

API_BASE = "/tmf-api/integrationHubManagement/v5"


def _no_sleep(_delay: float) -> None:
    return None


def _seed_system(
    db: FakeDSQL,
    system_id: str = "acme-fulfillment",
    *,
    operations: list[dict[str, Any]] | None = None,
    deleted_at: datetime | None = None,
) -> dict[str, Any]:
    """Seed one ``hub_system`` row directly (test setup)."""
    ops = (
        operations
        if operations is not None
        else [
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
        ]
    )
    return seed_system(
        db,
        system_id=system_id,
        base_url=f"https://{system_id}.test",
        operations=ops,
        deleted_at=deleted_at,
    )


def _assert_error(
    exc: TmfApiError, kind: TmfErrorKind, reason: str, *needles: str
) -> None:
    assert exc.kind == kind
    assert exc.reason == reason
    assert exc.code and exc.reason
    for needle in needles:
        assert needle in (exc.message or ""), (needle, exc.message)


def _register_capability(
    db: FakeDSQL, name: str = "provisionDevice", *, actor: str = "engineer-1"
) -> dict[str, Any]:
    return routing.create_capability({"name": name}, actor=actor)


def _create_adapter(
    db: FakeDSQL,
    *,
    capability: str = "provisionDevice",
    system_id: str = "acme-fulfillment",
    operation: str = "provisionDevice",
    actor: str = "engineer-1",
) -> dict[str, Any]:
    return routing.create_adapter(
        {"capability": capability, "systemId": system_id, "operation": operation},
        actor=actor,
    )


def _route_payload(
    adapter_id: str,
    *,
    capability: str = "provisionDevice",
    conditions: dict[str, Any] | None = None,
    priority: Any = 10,
    effective_from: str = "2026-12-01T00:00:00Z",
    effective_to: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "capability": capability,
        "conditions": conditions if conditions is not None else {"vendor": "ACME"},
        "priority": priority,
        "adapterId": adapter_id,
        "effectiveFrom": effective_from,
    }
    if effective_to is not None:
        payload["effectiveTo"] = effective_to
    return payload


@pytest.fixture
def route_setup(hub_env: dict[str, Any]) -> dict[str, Any]:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, "acme-fulfillment")
    _register_capability(db, "provisionDevice")
    adapter = _create_adapter(db)
    return {"db": db, "adapter_id": adapter["id"], "adapter": adapter}


# --------------------------------------------------------------------------
# Capability vocabulary (TMF630 registry)
# --------------------------------------------------------------------------


def test_capability_registry__register_and_read(hub_env: dict[str, Any]) -> None:
    db: FakeDSQL = hub_env["db"]
    created = routing.create_capability(
        {"name": "activateService", "description": "Activate a service at a site"},
        actor="engineer-1",
    )
    assert created["@type"] == "Capability"
    assert created["name"] == "activateService"
    assert created["description"] == "Activate a service at a site"
    assert created["href"] == f"{API_BASE}/capability/{created['id']}"
    assert created["id"]
    assert created["createdAt"].endswith("Z")
    assert created["updatedAt"].endswith("Z")
    assert not db.tables["hub_outbox"]
    assert routing.get_capability(created["id"]) == created


def test_capability_registry__invalid_name_rejected_naming_value(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_capability({"name": "Activate Service"}, actor="engineer-1")
    _assert_error(
        excinfo.value,
        TmfErrorKind.VALIDATION,
        "InvalidInput",
        "Activate Service",
        "name",
    )
    assert not db.tables["hub_capability"]


def test_capability_registry__duplicate_name_is_conflict(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    routing.create_capability({"name": "activateService"}, actor="engineer-1")
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_capability({"name": "activateService"}, actor="engineer-2")
    _assert_error(
        excinfo.value,
        TmfErrorKind.STATE_CONFLICT,
        "StateConflict",
        "activateService",
    )
    assert len(db.tables["hub_capability"]) == 1


def test_capability_registry__unknown_or_malformed_id_is_404(
    hub_env: dict[str, Any],
) -> None:
    for capability_id in ("cap-does-not-exist", str(uuid4()), "123"):
        with pytest.raises(TmfApiError) as excinfo:
            routing.get_capability(capability_id)
        _assert_error(excinfo.value, TmfErrorKind.NOT_FOUND, "NotFound", capability_id)


def test_capability_registry__list_paginated_ordered_and_fields_selected(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    for name in ("zetaCap", "alphaCap", "midCap"):
        routing.create_capability(
            {"name": name, "description": f"{name} description"}, actor="engineer-1"
        )
    items, total = routing.list_capabilities()
    assert total == 3
    assert [item["name"] for item in items] == ["alphaCap", "midCap", "zetaCap"]
    page, page_total = routing.list_capabilities(offset=1, limit=1)
    assert page_total == 3
    assert [item["name"] for item in page] == ["midCap"]

    selected, _ = routing.list_capabilities(fields="name")
    assert set(selected[0]) == {"id", "href", "@type", "name"}
    assert "description" not in selected[0]

    db.executed.clear()
    with pytest.raises(TmfApiError) as excinfo:
        routing.list_capabilities(fields="bogus")
    _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "bogus")
    assert db.executed == []
    with pytest.raises(TmfApiError) as excinfo:
        routing.list_capabilities(fields="name.first")
    _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "name.first")


# --------------------------------------------------------------------------
# Capability adapters
# --------------------------------------------------------------------------


def test_capability_adapter__create_read_and_list(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, "acme-fulfillment")
    _register_capability(db, "provisionDevice")
    adapter = routing.create_adapter(
        {
            "capability": "provisionDevice",
            "systemId": "acme-fulfillment",
            "operation": "provisionDevice",
        },
        actor="engineer-1",
    )
    assert adapter["@type"] == "CapabilityAdapter"
    assert adapter["capability"] == "provisionDevice"
    assert adapter["systemId"] == "acme-fulfillment"
    assert adapter["operation"] == "provisionDevice"
    assert adapter["href"] == f"{API_BASE}/capabilityAdapter/{adapter['id']}"
    assert adapter["createdAt"].endswith("Z")
    assert routing.get_adapter(adapter["id"]) == adapter

    items, total = routing.list_adapters(capability="provisionDevice")
    assert total == 1
    assert items == [adapter]
    assert routing.list_adapters(capability="ghostCap") == ([], 0)


def test_capability_adapter__unregistered_capability_rejected(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, "acme-fulfillment")
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_adapter(
            {
                "capability": "teleportCustomer",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
            actor="engineer-1",
        )
    _assert_error(
        excinfo.value,
        TmfErrorKind.VALIDATION,
        "UnknownReference",
        "teleportCustomer",
    )
    assert not db.tables["hub_capability_adapter"]


def test_capability_adapter__unregistered_system_rejected(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, "acme-fulfillment")
    _register_capability(db, "provisionDevice")
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_adapter(
            {
                "capability": "provisionDevice",
                "systemId": "ghost-system",
                "operation": "provisionDevice",
            },
            actor="engineer-1",
        )
    _assert_error(
        excinfo.value, TmfErrorKind.VALIDATION, "UnknownReference", "ghost-system"
    )
    assert not db.tables["hub_capability_adapter"]


def test_capability_adapter__soft_deleted_system_rejected(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, "acme-fulfillment", deleted_at=datetime.now(UTC))
    _register_capability(db, "provisionDevice")
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_adapter(
            {
                "capability": "provisionDevice",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
            actor="engineer-1",
        )
    _assert_error(
        excinfo.value, TmfErrorKind.VALIDATION, "UnknownReference", "acme-fulfillment"
    )
    assert not db.tables["hub_capability_adapter"]


def test_capability_adapter__undeclared_operation_rejected(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    _seed_system(
        db,
        "acme-fulfillment",
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/activate",
                "completion": "callback",
            }
        ],
    )
    _register_capability(db, "provisionDevice")
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_adapter(
            {
                "capability": "provisionDevice",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
            actor="engineer-1",
        )
    _assert_error(
        excinfo.value,
        TmfErrorKind.VALIDATION,
        "UnknownReference",
        "provisionDevice",
        "acme-fulfillment",
    )
    assert not db.tables["hub_capability_adapter"]


def test_capability_adapter__invalid_payload_rejected_naming_field(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, "acme-fulfillment")
    _register_capability(db, "provisionDevice")
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_adapter(
            {
                "capability": "Provision Device",
                "systemId": "acme-fulfillment",
                "operation": "provisionDevice",
            },
            actor="engineer-1",
        )
    _assert_error(
        excinfo.value,
        TmfErrorKind.VALIDATION,
        "InvalidInput",
        "Provision Device",
        "capability",
    )
    assert not db.tables["hub_capability_adapter"]


def test_capability_adapter__unknown_or_malformed_id_is_404(
    hub_env: dict[str, Any],
) -> None:
    for adapter_id in ("ca-does-not-exist", str(uuid4()), "nope"):
        with pytest.raises(TmfApiError) as excinfo:
            routing.get_adapter(adapter_id)
        _assert_error(excinfo.value, TmfErrorKind.NOT_FOUND, "NotFound", adapter_id)


def test_capability_adapter__fields_allow_list(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, "acme-fulfillment")
    _register_capability(db, "provisionDevice")
    adapter = _create_adapter(db)
    selected = routing.get_adapter(adapter["id"], fields="capability,operation")
    assert set(selected) == {"id", "href", "@type", "capability", "operation"}
    with pytest.raises(TmfApiError) as excinfo:
        routing.get_adapter(adapter["id"], fields="systemId.sub")
    _assert_error(
        excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "systemId.sub"
    )


# --------------------------------------------------------------------------
# Routing rules: create, validation, versions
# --------------------------------------------------------------------------


def test_routing_rules__create_writes_head_and_immutable_version(
    route_setup: dict[str, Any],
) -> None:
    adapter_id = route_setup["adapter_id"]
    route = routing.create_route(
        _route_payload(
            adapter_id,
            conditions={"vendor": "ACME", "region": "US"},
            priority=10,
        ),
        actor="engineer-1",
    )
    assert route["@type"] == "CapabilityRoute"
    assert route["href"] == f"{API_BASE}/capabilityRoute/{route['id']}"
    assert route["capability"] == "provisionDevice"
    assert route["conditions"] == {"vendor": "ACME", "region": "US"}
    assert route["priority"] == 10
    assert route["adapterId"] == adapter_id
    assert route["effectiveFrom"] == "2026-12-01T00:00:00Z"
    assert route["effectiveTo"] is None
    assert "effectiveTo" in route
    assert route["version"] == 1
    assert route["createdAt"].endswith("Z")
    assert routing.get_route(route["id"]) == route

    versions, total = routing.list_route_versions(route_id=route["id"])
    assert total == 1
    version = versions[0]
    assert version["routeId"] == route["id"]
    assert version["version"] == 1
    assert version["action"] == "created"
    assert version["actor"] == "engineer-1"
    assert version["createdAt"].endswith("Z")
    assert version["changedFields"] == sorted(
        ["capability", "conditions", "priority", "adapterId", "effectiveFrom"]
    )
    assert version["snapshot"] == {
        "capability": "provisionDevice",
        "conditions": {"vendor": "ACME", "region": "US"},
        "priority": 10,
        "adapterId": adapter_id,
        "effectiveFrom": "2026-12-01T00:00:00Z",
        "effectiveTo": None,
    }
    assert "snapshot" in version


def test_routing_rules__empty_conditions_default_rule_and_effective_to(
    route_setup: dict[str, Any],
) -> None:
    route = routing.create_route(
        _route_payload(
            route_setup["adapter_id"],
            conditions={},
            priority=100,
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2027-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    assert route["conditions"] == {}
    assert route["effectiveTo"] == "2027-01-01T00:00:00Z"
    versions, _ = routing.list_route_versions(route_id=route["id"])
    assert "effectiveTo" in versions[0]["changedFields"]
    assert versions[0]["snapshot"]["effectiveTo"] == "2027-01-01T00:00:00Z"
    assert versions[0]["snapshot"]["conditions"] == {}


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"conditions": {"country": "US"}}, "country"),
        ({"conditions": {"vendor": ""}}, "vendor"),
        ({"conditions": {"vendor": 5}}, "vendor"),
        ({"conditions": {"vendor": "x" * 257}}, "vendor"),
        ({"conditions": {"vendor": None}}, "vendor"),
        ({"capability": "Activate Service"}, "Activate Service"),
        ({"priority": 0}, "priority"),
        ({"priority": -5}, "priority"),
        ({"priority": "ten"}, "priority"),
        ({"priority": 10.5}, "priority"),
        ({"priority": True}, "priority"),
        ({"effectiveFrom": "not-a-date"}, "effectiveFrom"),
        ({"effectiveFrom": "2026-12-01"}, "effectiveFrom"),
        ({"effectiveTo": "2026-12-01"}, "effectiveTo"),
        ({"effectiveTo": "2026-11-01T00:00:00Z"}, "effectiveTo"),
        ({"effectiveTo": "2026-12-01T00:00:00Z"}, "effectiveTo"),
    ],
)
def test_routing_rules__invalid_save_rejected_naming_value(
    route_setup: dict[str, Any], overrides: dict[str, Any], needle: str
) -> None:
    db: FakeDSQL = route_setup["db"]
    payload = _route_payload(route_setup["adapter_id"])
    payload.update(overrides)
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_route(payload, actor="engineer-1")
    _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", needle)
    assert not db.tables["hub_capability_route"]


def test_routing_rules__unregistered_capability_rejected(
    route_setup: dict[str, Any],
) -> None:
    db: FakeDSQL = route_setup["db"]
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_route(
            _route_payload(route_setup["adapter_id"], capability="teleportCustomer"),
            actor="engineer-1",
        )
    _assert_error(
        excinfo.value,
        TmfErrorKind.VALIDATION,
        "UnknownReference",
        "teleportCustomer",
    )
    assert not db.tables["hub_capability_route"]


def test_routing_rules__unknown_or_malformed_adapter_rejected(
    route_setup: dict[str, Any],
) -> None:
    db: FakeDSQL = route_setup["db"]
    missing = str(uuid4())
    for adapter_id, needle in ((missing, missing), ("not-a-uuid", "not-a-uuid")):
        with pytest.raises(TmfApiError) as excinfo:
            routing.create_route(_route_payload(adapter_id), actor="engineer-1")
        _assert_error(
            excinfo.value,
            TmfErrorKind.VALIDATION,
            "UnknownReference",
            needle,
        )
    assert not db.tables["hub_capability_route"]


def test_routing_rules__adapter_of_another_capability_rejected(
    route_setup: dict[str, Any],
) -> None:
    db: FakeDSQL = route_setup["db"]
    _register_capability(db, "activateService")
    other = _create_adapter(
        db,
        capability="activateService",
        operation="activateService",
    )
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_route(
            _route_payload(other["id"], capability="provisionDevice"),
            actor="engineer-1",
        )
    _assert_error(
        excinfo.value,
        TmfErrorKind.VALIDATION,
        "UnknownReference",
        "provisionDevice",
        other["id"],
    )
    assert not db.tables["hub_capability_route"]


def test_routing_rules__duplicate_priority_conflict_names_conflicting_rule(
    route_setup: dict[str, Any],
) -> None:
    db: FakeDSQL = route_setup["db"]
    first = routing.create_route(
        _route_payload(route_setup["adapter_id"], conditions={"vendor": "ACME"}),
        actor="engineer-1",
    )
    with pytest.raises(TmfApiError) as excinfo:
        routing.create_route(
            _route_payload(route_setup["adapter_id"], conditions={"vendor": "BETA"}),
            actor="engineer-2",
        )
    _assert_error(
        excinfo.value,
        TmfErrorKind.STATE_CONFLICT,
        "StateConflict",
        first["id"],
    )
    assert len(db.tables["hub_capability_route"]) == 1


def test_routing_rules__patch_appends_version_and_keeps_original(
    route_setup: dict[str, Any],
) -> None:
    route = routing.create_route(
        _route_payload(route_setup["adapter_id"], conditions={"vendor": "ACME"}),
        actor="engineer-1",
    )
    v1_before, _ = routing.list_route_versions(route_id=route["id"])

    updated = routing.patch_route(
        route["id"],
        {"conditions": {"region": "US"}, "effectiveTo": "2027-01-01T00:00:00Z"},
        actor="engineer-2",
    )
    assert updated["version"] == 2
    assert updated["capability"] == "provisionDevice"
    assert updated["conditions"] == {"vendor": "ACME", "region": "US"}
    assert updated["effectiveTo"] == "2027-01-01T00:00:00Z"
    assert updated["effectiveFrom"] == "2026-12-01T00:00:00Z"
    assert routing.get_route(route["id"])["version"] == 2
    assert routing.get_route(route["id"])["conditions"] == {
        "vendor": "ACME",
        "region": "US",
    }

    versions, total = routing.list_route_versions(route_id=route["id"])
    assert total == 2
    v2, v1 = versions[0], versions[1]
    assert v2["version"] == 2
    assert v2["action"] == "updated"
    assert v2["actor"] == "engineer-2"
    assert v2["changedFields"] == ["conditions", "effectiveTo"]
    assert v2["snapshot"] == {
        "capability": "provisionDevice",
        "conditions": {"vendor": "ACME", "region": "US"},
        "priority": 10,
        "adapterId": route_setup["adapter_id"],
        "effectiveFrom": "2026-12-01T00:00:00Z",
        "effectiveTo": "2027-01-01T00:00:00Z",
    }
    assert v1 == v1_before[0]
    assert v1["version"] == 1
    assert v1["action"] == "created"
    assert v1["actor"] == "engineer-1"
    assert v1["snapshot"]["conditions"] == {"vendor": "ACME"}
    assert v1["snapshot"]["effectiveTo"] is None


def test_routing_rules__patch_refuses_capability_unknown_key_and_null(
    route_setup: dict[str, Any],
) -> None:
    route = routing.create_route(
        _route_payload(route_setup["adapter_id"]), actor="engineer-1"
    )
    cases: list[tuple[dict[str, Any], str]] = [
        ({"capability": "activateService"}, "capability"),
        ({"nope": 1}, "nope"),
        ({"priority": None}, "priority"),
        ({"effectiveTo": None}, "effectiveTo"),
        ({"conditions": None}, "conditions"),
        ({"priority": 0}, "priority"),
        ({"priority": "ten"}, "priority"),
        ({"effectiveTo": "2026-11-01T00:00:00Z"}, "effectiveTo"),
    ]
    for patch, needle in cases:
        with pytest.raises(TmfApiError) as excinfo:
            routing.patch_route(route["id"], patch, actor="engineer-2")
        _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", needle)
    assert routing.get_route(route["id"])["version"] == 1
    assert routing.get_route(route["id"])["capability"] == "provisionDevice"
    versions, total = routing.list_route_versions(route_id=route["id"])
    assert total == 1
    assert versions[0]["actor"] == "engineer-1"


def test_routing_rules__noop_patch_creates_no_version(
    route_setup: dict[str, Any],
) -> None:
    db: FakeDSQL = route_setup["db"]
    route = routing.create_route(
        _route_payload(route_setup["adapter_id"], conditions={"vendor": "ACME"}),
        actor="engineer-1",
    )
    db.executed.clear()
    same = routing.patch_route(
        route["id"],
        {"priority": 10, "conditions": {"vendor": "ACME"}},
        actor="engineer-2",
    )
    assert same == route
    assert routing.patch_route(route["id"], {}, actor="engineer-2") == route
    assert not any(sql.lstrip().upper().startswith("UPDATE") for sql, _ in db.executed)
    versions, total = routing.list_route_versions(route_id=route["id"])
    assert total == 1
    assert versions[0]["actor"] == "engineer-1"


def test_routing_rules__patch_duplicate_priority_conflict(
    route_setup: dict[str, Any],
) -> None:
    first = routing.create_route(
        _route_payload(route_setup["adapter_id"], priority=10),
        actor="engineer-1",
    )
    second = routing.create_route(
        _route_payload(route_setup["adapter_id"], priority=20),
        actor="engineer-1",
    )
    with pytest.raises(TmfApiError) as excinfo:
        routing.patch_route(second["id"], {"priority": 10}, actor="engineer-2")
    _assert_error(
        excinfo.value,
        TmfErrorKind.STATE_CONFLICT,
        "StateConflict",
        first["id"],
    )
    unchanged = routing.get_route(second["id"])
    assert unchanged["version"] == 1
    assert unchanged["priority"] == 20
    _versions, total = routing.list_route_versions(route_id=second["id"])
    assert total == 1


def test_routing_rules__patch_adapter_reference_validation(
    route_setup: dict[str, Any],
) -> None:
    db: FakeDSQL = route_setup["db"]
    route = routing.create_route(
        _route_payload(route_setup["adapter_id"]), actor="engineer-1"
    )
    _register_capability(db, "activateService")
    other = _create_adapter(
        db, capability="activateService", operation="activateService"
    )
    missing = str(uuid4())
    cases: list[tuple[str, list[str]]] = [
        (other["id"], ["provisionDevice", other["id"]]),
        (missing, [missing]),
        ("not-a-uuid", ["not-a-uuid"]),
    ]
    for adapter_id, needles in cases:
        with pytest.raises(TmfApiError) as excinfo:
            routing.patch_route(
                route["id"], {"adapterId": adapter_id}, actor="engineer-2"
            )
        _assert_error(
            excinfo.value, TmfErrorKind.VALIDATION, "UnknownReference", *needles
        )
    assert routing.get_route(route["id"])["version"] == 1
    assert routing.get_route(route["id"])["adapterId"] == route_setup["adapter_id"]


def test_routing_rules__unknown_or_malformed_id_is_404(
    route_setup: dict[str, Any],
) -> None:
    for route_id in ("route-does-not-exist", str(uuid4()), "nope"):
        with pytest.raises(TmfApiError) as excinfo:
            routing.get_route(route_id)
        _assert_error(excinfo.value, TmfErrorKind.NOT_FOUND, "NotFound", route_id)
        with pytest.raises(TmfApiError) as excinfo:
            routing.list_route_versions(route_id=route_id)
        _assert_error(excinfo.value, TmfErrorKind.NOT_FOUND, "NotFound", route_id)


def test_routing_rules__list_filter_order_paging_and_fields(
    route_setup: dict[str, Any],
) -> None:
    db: FakeDSQL = route_setup["db"]
    adapter_id = route_setup["adapter_id"]
    r20 = routing.create_route(
        _route_payload(adapter_id, priority=20, conditions={"vendor": "BETA"}),
        actor="engineer-1",
    )
    r10 = routing.create_route(
        _route_payload(adapter_id, priority=10, conditions={"vendor": "ACME"}),
        actor="engineer-1",
    )
    _register_capability(db, "activateService")
    act_adapter = _create_adapter(
        db, capability="activateService", operation="activateService"
    )
    act_rule = routing.create_route(
        _route_payload(
            act_adapter["id"], capability="activateService", priority=5, conditions={}
        ),
        actor="engineer-1",
    )

    filtered, total = routing.list_routes(capability="provisionDevice")
    assert total == 2
    assert [row["id"] for row in filtered] == [r10["id"], r20["id"]]

    all_rows, all_total = routing.list_routes()
    assert all_total == 3
    assert [row["id"] for row in all_rows] == [act_rule["id"], r10["id"], r20["id"]]

    page, page_total = routing.list_routes(offset=1, limit=1)
    assert page_total == 3
    assert [row["id"] for row in page] == [r10["id"]]

    assert routing.list_routes(capability="ghostCap") == ([], 0)

    db.executed.clear()
    with pytest.raises(TmfApiError) as excinfo:
        routing.list_routes(capability="Bad Name")
    _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "capability")
    assert db.executed == []

    db.executed.clear()
    with pytest.raises(TmfApiError) as excinfo:
        routing.list_routes(limit=0)
    _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "limit")
    assert db.executed == []
    with pytest.raises(TmfApiError) as excinfo:
        routing.list_routes(offset=-1)
    _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "offset")
    assert db.executed == []

    selected = routing.get_route(r10["id"], fields="capability,priority,effectiveTo")
    assert set(selected) == {
        "id",
        "href",
        "@type",
        "capability",
        "priority",
        "effectiveTo",
    }
    assert "conditions" not in selected
    with pytest.raises(TmfApiError) as excinfo:
        routing.get_route(r10["id"], fields="conditions.vendor")
    _assert_error(
        excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "conditions.vendor"
    )

    versions, version_total = routing.list_route_versions(
        route_id=r10["id"], fields="actor,changedFields"
    )
    assert version_total == 1
    assert set(versions[0]) == {"routeId", "version", "actor", "changedFields"}
    with pytest.raises(TmfApiError) as excinfo:
        routing.list_route_versions(route_id=r10["id"], fields="nope")
    _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "nope")


def test_routing_rules__paging_and_filter_parsing() -> None:
    assert routing.parse_paging({}) == (0, 50)
    assert routing.parse_paging({"offset": "5", "limit": "10"}) == (5, 10)
    assert routing.parse_paging({"offset": "", "limit": ""}) == (0, 50)
    cases: list[tuple[dict[str, str], str]] = [
        ({"offset": "-1"}, "offset"),
        ({"offset": "x"}, "offset"),
        ({"limit": "0"}, "limit"),
        ({"limit": "1001"}, "limit"),
        ({"limit": "x"}, "limit"),
    ]
    for query, needle in cases:
        with pytest.raises(TmfApiError) as excinfo:
            routing.parse_paging(query)
        _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", needle)

    assert routing.parse_capability_filter({}) is None
    assert (
        routing.parse_capability_filter({"capability": "provisionDevice"})
        == "provisionDevice"
    )
    for value in ("", "Bad Name"):
        with pytest.raises(TmfApiError) as excinfo:
            routing.parse_capability_filter({"capability": value})
        _assert_error(
            excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", "capability"
        )


# --------------------------------------------------------------------------
# Repository helpers + fake support (parameterized SQL, half-open window)
# --------------------------------------------------------------------------


def test_repository__routing_helpers_roundtrip_on_extended_fake() -> None:
    db = FakeDSQL()
    provider = FakeProvider(db)
    now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    cap_id = str(uuid4())
    adapter_id = str(uuid4())
    route_id = str(uuid4())

    def create(conn: Any) -> None:
        repo.insert_capability(
            conn,
            capability_id=cap_id,
            name="activateService",
            description="Activate",
            actor="engineer-1",
        )
        repo.insert_adapter(
            conn,
            adapter_id=adapter_id,
            capability_name="activateService",
            system_id="cosmos",
            operation="activateService",
            actor="engineer-1",
        )
        repo.insert_route_with_version(
            conn,
            route_id=route_id,
            capability_name="activateService",
            adapter_id=adapter_id,
            priority=10,
            effective_from=now,
            effective_to=None,
            conditions={"vendor": "ACME"},
            actor="engineer-1",
        )

    transaction(create, provider=provider, sleep=_no_sleep)

    capability = repo.load_capability(db, cap_id)
    assert capability is not None
    assert capability["name"] == "activateService"
    assert capability["description"] == "Activate"
    assert capability["created_by"] == "engineer-1"
    assert repo.load_capability_by_name(db, "activateService") == capability
    assert repo.load_capability_by_name(db, "missing") is None
    assert repo.count_capabilities(db) == 1
    assert [row["id"] for row in repo.list_capabilities(db)] == [cap_id]

    adapter = repo.load_adapter(db, adapter_id)
    assert adapter is not None
    assert adapter["capability_name"] == "activateService"
    assert adapter["system_id"] == "cosmos"
    assert adapter["operation"] == "activateService"
    assert repo.count_adapters(db) == 1
    assert repo.count_adapters(db, capability_name="activateService") == 1
    assert repo.count_adapters(db, capability_name="nope") == 0
    assert [
        row["id"] for row in repo.list_adapters(db, capability_name="activateService")
    ] == [adapter_id]
    assert repo.list_adapters(db, capability_name="nope") == []

    route = repo.load_route(db, route_id)
    assert route is not None
    assert route["current_version"] == 1
    assert route["capability_name"] == "activateService"
    assert route["adapter_id"] == adapter_id
    assert route["priority"] == 10
    assert route["conditions"] == {"vendor": "ACME"}
    assert route["effective_to"] is None
    assert repo.count_routes(db) == 1
    assert repo.count_routes(db, capability_name="activateService") == 1
    assert repo.count_routes(db, capability_name="nope") == 0
    assert [
        row["id"] for row in repo.list_routes(db, capability_name="activateService")
    ] == [route_id]
    assert repo.count_route_versions(db, route_id=route_id) == 1
    versions = repo.list_route_versions(db, route_id=route_id)
    assert len(versions) == 1
    assert versions[0]["action"] == "created"
    assert versions[0]["actor"] == "engineer-1"
    assert versions[0]["version"] == 1
    assert versions[0]["snapshot"]["capability"] == "activateService"

    effective = repo.select_effective_routes(
        db, capability_name="activateService", instant=now
    )
    assert [row["id"] for row in effective] == [route_id]
    assert effective[0]["current_version"] == 1

    def update(conn: Any) -> bool:
        return repo.update_route_with_version(
            conn,
            route_id=route_id,
            capability_name="activateService",
            adapter_id=adapter_id,
            priority=20,
            effective_from=now,
            effective_to=None,
            conditions={"vendor": "ACME", "region": "US"},
            actor="engineer-2",
            changed_fields=["conditions", "priority"],
            new_version=2,
        )

    assert transaction(update, provider=provider, sleep=_no_sleep) is True
    updated = repo.load_route(db, route_id)
    assert updated is not None
    assert updated["current_version"] == 2
    assert updated["priority"] == 20
    assert updated["conditions"] == {"vendor": "ACME", "region": "US"}
    assert repo.count_route_versions(db, route_id=route_id) == 2
    versions = repo.list_route_versions(db, route_id=route_id)
    assert [row["version"] for row in versions] == [2, 1]
    assert versions[0]["action"] == "updated"
    assert versions[0]["actor"] == "engineer-2"
    assert sorted(versions[0]["changed_fields"]) == ["conditions", "priority"]
    assert updated["updated_by"] == "engineer-2"

    # load_system_any includes soft-deleted rows (resolution never live-checks).
    db.seed(
        "hub_system",
        {
            "id": "cosmos",
            "name": "Cosmos",
            "description": None,
            "kind": "fulfillment",
            "mode": "simulator",
            "base_url": "https://cosmos.test",
            "auth": {"type": "none"},
            "callback": {"mode": "webhook", "verification": "hmac-sha256"},
            "timeouts": {"connectMs": 3000, "readMs": 15000},
            "retry": {
                "maxAttempts": 5,
                "initialInterval": "PT2S",
                "backoffCoefficient": 2.0,
                "maxInterval": "PT5M",
            },
            "rate_limit": {"requestsPerSecond": 10, "burst": 20},
            "operations": [
                {
                    "name": "activateService",
                    "method": "POST",
                    "path": "/activate",
                    "completion": "callback",
                }
            ],
            "health": {"path": "/health", "intervalMinutes": 5},
            "queue": None,
            "deleted_at": now,
        },
    )
    assert repo.load_system(db, "cosmos") is None
    any_system = repo.load_system_any(db, "cosmos")
    assert any_system is not None
    assert any_system["deleted_at"] is not None
    assert any_system["operations"][0]["name"] == "activateService"


def test_repository__routing_sql_is_parameterized_and_window_half_open() -> None:
    db = FakeDSQL()
    provider = FakeProvider(db)
    cap_id = str(uuid4())
    adapter_id = str(uuid4())
    sentinel = "SENTINEL-CONDITION-VALUE-123"
    start = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    end = datetime(2028, 1, 1, 0, 0, tzinfo=UTC)

    def seed_data(conn: Any) -> None:
        repo.insert_capability(
            conn,
            capability_id=cap_id,
            name="provisionDevice",
            description=None,
            actor="engineer-1",
        )
        repo.insert_adapter(
            conn,
            adapter_id=adapter_id,
            capability_name="provisionDevice",
            system_id="cosmos",
            operation="provisionDevice",
            actor="engineer-1",
        )
        for priority, effective_to in ((20, end), (5, end), (30, None)):
            route_id = str(uuid4())
            repo.insert_route_with_version(
                conn,
                route_id=route_id,
                capability_name="provisionDevice",
                adapter_id=adapter_id,
                priority=priority,
                effective_from=start,
                effective_to=effective_to,
                conditions={"vendor": sentinel},
                actor="engineer-1",
            )

    transaction(seed_data, provider=provider, sleep=_no_sleep)

    sqls = [sql for sql, _params in db.executed]
    assert all(sentinel not in sql for sql in sqls)
    assert all("provisionDevice" not in sql for sql in sqls)
    assert all("%s" in sql for sql in sqls)

    def effective_at(instant: datetime) -> list[dict[str, Any]]:
        return transaction(
            lambda conn: repo.select_effective_routes(
                conn, capability_name="provisionDevice", instant=instant
            ),
            provider=provider,
            sleep=_no_sleep,
        )

    assert effective_at(datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)) == []
    at_start = effective_at(start)
    assert [row["priority"] for row in at_start] == [5, 20, 30]
    at_mid = effective_at(datetime(2027, 6, 1, 0, 0, tzinfo=UTC))
    assert [row["priority"] for row in at_mid] == [5, 20, 30]
    at_end = effective_at(end)
    assert [row["priority"] for row in at_end] == [30]  # 5 and 20 end exclusive
    assert {row["priority"] for row in at_end} == {30}

    effective_sqls = [
        (sql, params) for sql, params in db.executed if "effective_from <= %s" in sql
    ]
    assert effective_sqls
    for sql, params in effective_sqls:
        assert "ORDER BY priority" in sql
        assert "effective_to IS NULL OR %s < effective_to" in sql
        assert sql.count("%s") == 3
        assert params[0] == "provisionDevice"
        assert params[1] == params[2]
    start_sql, start_params = next(
        (sql, params) for sql, params in effective_sqls if params[1] == start
    )
    assert start_sql.count("%s") == 3
    assert start_params == ("provisionDevice", start, start)


# --------------------------------------------------------------------------
# Resolution query (service)
# --------------------------------------------------------------------------


def _seed_resolution_env(
    hub_env: dict[str, Any],
    *,
    operations: list[dict[str, Any]] | None = None,
    system_id: str = "acme-fulfillment",
) -> FakeDSQL:
    db: FakeDSQL = hub_env["db"]
    _seed_system(db, system_id, operations=operations)
    return db


def test_resolution__smallest_priority_wins_and_returns_automated(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/activate",
                "completion": "callback",
            }
        ],
    )
    _seed_system(
        db,
        "shared-system",
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/activate",
                "completion": "poll",
            }
        ],
    )
    _register_capability(db, "activateService")
    acme = _create_adapter(
        db, capability="activateService", operation="activateService"
    )
    shared = _create_adapter(
        db,
        capability="activateService",
        system_id="shared-system",
        operation="activateService",
    )
    shared_rule = routing.create_route(
        _route_payload(
            shared["id"],
            capability="activateService",
            conditions={"region": "US"},
            priority=20,
            effective_from="2026-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    acme_rule = routing.create_route(
        _route_payload(
            acme["id"],
            capability="activateService",
            conditions={"region": "US", "vendor": "ACME"},
            priority=5,
            effective_from="2026-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    before = copy.deepcopy(db.tables)
    executed_before = len(db.executed)
    query = {
        "capability": "activateService",
        "vendor": "ACME",
        "region": "US",
        "instant": "2026-12-15T10:00:00Z",
    }
    result = routing.resolve_capability(query)
    again = routing.resolve_capability(query)
    assert result == again
    assert result == {
        "capability": "activateService",
        "instant": "2026-12-15T10:00:00Z",
        "resolvedAt": "2026-12-15T10:00:00Z",
        "adapterKind": "automated",
        "adapterId": acme["id"],
        "routingRuleId": acme_rule["id"],
        "routingRuleVersion": 1,
        "systemId": "acme-fulfillment",
        "operation": "activateService",
        "completionMode": "callback",
    }
    assert shared_rule["id"] != acme_rule["id"]
    # Side-effect-free: no write, no outbox row, only SELECT statements.
    assert db.tables == before
    assert not db.tables["hub_outbox"]
    new_sql = [sql for sql, _ in db.executed[executed_before:]]
    assert new_sql
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in new_sql)


def test_resolution__manual_fallback_mismatch_and_per_capability_isolation(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/activate",
                "completion": "callback",
            },
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/provision",
                "completion": "sync",
            },
            {
                "name": "scheduleInstall",
                "method": "POST",
                "path": "/schedule",
                "completion": "sync",
            },
        ],
    )
    _register_capability(db, "provisionDevice")
    _register_capability(db, "activateService")
    _register_capability(db, "scheduleInstall")

    _seed_system(
        db,
        "gamma-fulfillment",
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/activate",
                "completion": "callback",
            }
        ],
    )
    gamma = _create_adapter(
        db,
        capability="activateService",
        system_id="gamma-fulfillment",
        operation="activateService",
    )
    routing.create_route(
        _route_payload(
            gamma["id"],
            capability="activateService",
            conditions={"vendor": "GAMMA"},
            priority=10,
            effective_from="2026-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    shared_adapter = _create_adapter(
        db,
        capability="scheduleInstall",
        operation="scheduleInstall",
    )
    acme_sched_adapter = _create_adapter(
        db,
        capability="scheduleInstall",
        system_id="acme-fulfillment",
        operation="scheduleInstall",
    )
    routing.create_route(
        _route_payload(
            shared_adapter["id"],
            capability="scheduleInstall",
            conditions={},
            priority=100,
            effective_from="2026-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    routing.create_route(
        _route_payload(
            acme_sched_adapter["id"],
            capability="scheduleInstall",
            conditions={"vendor": "ACME"},
            priority=10,
            effective_from="2026-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )

    instant = "2026-12-15T10:00:00Z"
    provision = routing.resolve_capability(
        {"capability": "provisionDevice", "vendor": "GAMMA", "instant": instant}
    )
    assert provision == {
        "capability": "provisionDevice",
        "instant": instant,
        "resolvedAt": instant,
        "adapterKind": "manual",
    }
    for key in (
        "adapterId",
        "routingRuleId",
        "routingRuleVersion",
        "systemId",
        "operation",
        "completionMode",
    ):
        assert key not in provision

    activate = routing.resolve_capability(
        {"capability": "activateService", "vendor": "GAMMA", "instant": instant}
    )
    assert activate["adapterKind"] == "automated"
    assert activate["adapterId"] == gamma["id"]

    # Default rule matches any context; the priority-10 ACME rule wins over it
    # only when its condition matches.
    default_result = routing.resolve_capability(
        {"capability": "scheduleInstall", "vendor": "BETA", "instant": instant}
    )
    assert default_result["adapterKind"] == "automated"
    assert default_result["adapterId"] == shared_adapter["id"]
    acme_result = routing.resolve_capability(
        {"capability": "scheduleInstall", "vendor": "ACME", "instant": instant}
    )
    assert acme_result["adapterId"] == acme_sched_adapter["id"]

    # Case-sensitive mismatch resolves to manual.
    mismatch = routing.resolve_capability(
        {
            "capability": "activateService",
            "vendor": "gamma",
            "instant": instant,
        }
    )
    assert mismatch["adapterKind"] == "manual"


def test_resolution__effective_window_boundaries(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/provision",
                "completion": "sync",
            }
        ],
    )
    _register_capability(db, "provisionDevice")
    adapter = _create_adapter(db)
    routing.create_route(
        _route_payload(
            adapter["id"],
            conditions={},
            priority=10,
            effective_from="2027-01-01T00:00:00Z",
            effective_to="2028-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )

    def resolve(instant: str) -> str:
        return str(
            routing.resolve_capability(
                {"capability": "provisionDevice", "instant": instant}
            )["adapterKind"]
        )

    assert resolve("2026-12-31T23:59:59Z") == "manual"
    assert resolve("2027-01-01T00:00:00Z") == "automated"
    assert resolve("2027-06-01T00:00:00Z") == "automated"
    assert resolve("2028-01-01T00:00:00Z") == "manual"


def test_resolution__query_validation_rejects_malformed(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    cases: list[tuple[dict[str, str], str]] = [
        ({}, "capability"),
        ({"capability": "ActivateService"}, "ActivateService"),
        ({"capability": "activateService", "country": "US"}, "country"),
        ({"capability": "activateService", "vendor": ""}, "vendor"),
        ({"capability": "activateService", "vendor": "x" * 257}, "vendor"),
        ({"capability": "activateService", "instant": "tomorrow"}, "instant"),
        ({"capability": "activateService", "instant": ""}, "instant"),
    ]
    for query, needle in cases:
        db.executed.clear()
        with pytest.raises(TmfApiError) as excinfo:
            routing.resolve_capability(query)
        _assert_error(excinfo.value, TmfErrorKind.VALIDATION, "InvalidInput", needle)
        assert db.executed == []


def test_resolution__unregistered_capability_is_404(
    hub_env: dict[str, Any],
) -> None:
    db: FakeDSQL = hub_env["db"]
    db.executed.clear()
    with pytest.raises(TmfApiError) as excinfo:
        routing.resolve_capability({"capability": "teleportCustomer"})
    _assert_error(excinfo.value, TmfErrorKind.NOT_FOUND, "NotFound", "teleportCustomer")
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE")) for sql, _ in db.executed
    )


def test_resolution__instant_defaults_to_now_and_normalizes_to_utc(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/activate",
                "completion": "callback",
            }
        ],
    )
    _register_capability(db, "activateService")
    adapter = _create_adapter(
        db, capability="activateService", operation="activateService"
    )
    routing.create_route(
        _route_payload(
            adapter["id"],
            capability="activateService",
            conditions={},
            priority=5,
            effective_from="2020-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    before = datetime.now(UTC)
    result = routing.resolve_capability({"capability": "activateService"})
    after = datetime.now(UTC)
    assert result["instant"] == result["resolvedAt"]
    assert result["instant"].endswith("Z")
    parsed = datetime.fromisoformat(result["instant"])
    assert parsed.utcoffset() == timedelta(0)
    assert before <= parsed <= after
    assert result["adapterKind"] == "automated"

    naive = routing.resolve_capability(
        {"capability": "activateService", "instant": "2026-12-15T10:00:00"}
    )
    assert naive["instant"] == "2026-12-15T10:00:00Z"
    assert naive["resolvedAt"] == naive["instant"]

    offset = routing.resolve_capability(
        {"capability": "activateService", "instant": "2026-12-15T12:00:00+02:00"}
    )
    assert offset["instant"] == "2026-12-15T10:00:00Z"
    assert offset["resolvedAt"] == offset["instant"]


def test_resolution__omits_completion_mode_when_operation_not_declared(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/provision",
                "completion": "sync",
            }
        ],
    )
    _register_capability(db, "provisionDevice")
    adapter = _create_adapter(db)
    rule = routing.create_route(
        _route_payload(
            adapter["id"],
            conditions={},
            priority=10,
            effective_from="2020-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    # Simulate a later system patch removing the declared operation.
    db.tables["hub_system"][("acme-fulfillment",)]["operations"] = [
        {
            "name": "activateService",
            "method": "POST",
            "path": "/activate",
            "completion": "callback",
        }
    ]
    result = routing.resolve_capability(
        {"capability": "provisionDevice", "instant": "2026-12-15T10:00:00Z"}
    )
    assert result["adapterKind"] == "automated"
    assert result["adapterId"] == adapter["id"]
    assert result["routingRuleId"] == rule["id"]
    assert result["routingRuleVersion"] == 1
    assert result["systemId"] == "acme-fulfillment"
    assert result["operation"] == "provisionDevice"
    assert "completionMode" not in result


def test_resolution__omits_completion_mode_when_system_row_missing(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/provision",
                "completion": "sync",
            }
        ],
    )
    _register_capability(db, "provisionDevice")
    adapter = _create_adapter(db)
    routing.create_route(
        _route_payload(
            adapter["id"],
            conditions={},
            priority=10,
            effective_from="2020-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    db.tables["hub_system"].pop(("acme-fulfillment",), None)
    result = routing.resolve_capability(
        {"capability": "provisionDevice", "instant": "2026-12-15T10:00:00Z"}
    )
    assert result["adapterKind"] == "automated"
    assert result["systemId"] == "acme-fulfillment"
    assert result["operation"] == "provisionDevice"
    assert "completionMode" not in result


def test_resolution__soft_deleted_system_still_resolves_automated(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/provision",
                "completion": "sync",
            }
        ],
    )
    _register_capability(db, "provisionDevice")
    adapter = _create_adapter(db)
    routing.create_route(
        _route_payload(
            adapter["id"],
            conditions={},
            priority=10,
            effective_from="2020-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    db.tables["hub_system"][("acme-fulfillment",)]["deleted_at"] = datetime.now(UTC)
    result = routing.resolve_capability(
        {"capability": "provisionDevice", "instant": "2026-12-15T10:00:00Z"}
    )
    assert result["adapterKind"] == "automated"
    assert result["adapterId"] == adapter["id"]
    assert result["completionMode"] == "sync"


def test_routing__scheduled_rule_takes_effect_without_deploy(
    hub_env: dict[str, Any],
) -> None:
    db = _seed_resolution_env(
        hub_env,
        operations=[
            {
                "name": "provisionDevice",
                "method": "POST",
                "path": "/provision",
                "completion": "sync",
            }
        ],
    )
    _register_capability(db, "provisionDevice")
    _register_capability(db, "activateService")
    adapter = _create_adapter(db)
    routing.create_route(
        _route_payload(
            adapter["id"],
            conditions={"vendor": "BETA"},
            priority=10,
            effective_from="2027-01-01T00:00:00Z",
        ),
        actor="engineer-1",
    )
    before = routing.resolve_capability(
        {
            "capability": "provisionDevice",
            "vendor": "BETA",
            "instant": "2026-12-31T23:59:59Z",
        }
    )
    assert before["adapterKind"] == "manual"
    at = routing.resolve_capability(
        {
            "capability": "provisionDevice",
            "vendor": "BETA",
            "instant": "2027-01-01T00:00:00Z",
        }
    )
    assert at["adapterKind"] == "automated"
    assert at["adapterId"] == adapter["id"]
    assert at["systemId"] == "acme-fulfillment"
    assert at["operation"] == "provisionDevice"
