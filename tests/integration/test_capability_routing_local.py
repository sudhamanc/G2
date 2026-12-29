"""Local integration suite: integration-hub capability routing registry
(add-capability-registry, task 5.2).

The real ``integration_hub.router.handler`` runs in-process over the contract
WSGI harness (``tests/contract/integration_hub_wsgi.py``) with the service's
in-memory DSQL fake (the ``test_integration_hub_local.py`` pattern — there is
no local DSQL container in this repository), moto for the DynamoDB idempotency
table, and the harness's fake policy/secrets/poster seams. No sleeps, no real
AWS.

Flows covered (each maps to an ``integration-hub`` spec-delta scenario or a
threat-model item; full matrix in ``factory/test-report.md``):

- migrations ``0024``–``0029`` apply in order through
  ``galaxy_common.db.migrate`` and re-run as a no-op;
- capability / adapter / routing-rule CRUD, immutable versions + audit actor /
  ``changedFields``, idempotent replay of the creates;
- resolution: smallest priority wins, absent attribute does not match a
  declared condition, zero-condition default rule, exact half-open effective
  window boundaries (``effectiveFrom`` inclusive, ``effectiveTo`` exclusive),
  per-capability manual fallback;
- resolution is side-effect-free: identical result on repetition, no table
  writes, no outbox rows, no outbound target call;
- effective-dated changes take effect with no deployment;
- policy allow / deny / VP outage (503 with failed audit), the test-only
  ``GALAXY_POLICY_FORCE_FAIL`` toggle, and the CPM deny matrix;
- threat-model F-2: an unauthorized crafted/over-long resolution query gets
  403 before any 404 disclosure, and no unvalidated value reaches the Cedar
  resource id, the audit target or the logs.

Run (from the repository root)::

    uv run pytest tests/integration/test_capability_routing_local.py -q
"""

from __future__ import annotations

import copy
import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import integration_hub_wsgi as hub

BASE = "/tmf-api/integrationHubManagement/v5"
CAPABILITY = f"{BASE}/capability"
ADAPTERS = f"{BASE}/capabilityAdapter"
ROUTES = f"{BASE}/capabilityRoute"
RESOLUTION = f"{BASE}/capabilityResolution"

MIGRATIONS_DIR = ROOT / "services" / "integration-hub" / "migrations"

#: The harness sets fake AWS credentials via ``os.environ.setdefault`` at
#: import (the ``test_integration_hub_local.py`` precedent): scope the
#: pollution to this module so a combined run keeps real env credentials for
#: the cloud suites' own calls.
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    saved = {k: os.environ.pop(k, None) for k in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    yield
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_aws() -> Any:
    with hub.idempotency_table_env(), mock_aws():
        hub.install_aws()
        yield


def _clear_idempotency_table() -> None:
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


@pytest.fixture(autouse=True)
def _fresh_hub() -> Any:
    """Fresh fakes + idempotency store for every test (per-test isolation)."""
    hub.reset_harness()
    _clear_idempotency_table()
    with hub.caller_injection():
        yield


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _rows(table: str) -> list[dict[str, Any]]:
    tables = hub.dsql().tables
    value = tables.get(table)
    if value is None:
        return []
    return list(value.values()) if isinstance(value, dict) else list(value)


def _assert_tmf_error(result: Any, status: int, reason: str | None = None) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"
    if reason is not None:
        assert result.body["reason"] == reason, result.body


def _seed_system(system_id: str = "acme-fulfillment", **extra: Any) -> dict[str, Any]:
    return hub.seed_system(
        hub.dsql(),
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


def _create_capability(name: str, *, key: str | None = None) -> Any:
    return hub.call(
        "POST",
        CAPABILITY,
        headers={"Idempotency-Key": key or f"cap-{name}"},
        json_body={"name": name, "description": f"{name} capability"},
    )


def _create_adapter(
    capability: str,
    system_id: str = "acme-fulfillment",
    operation: str = "activateService",
    *,
    key: str | None = None,
) -> Any:
    return hub.call(
        "POST",
        ADAPTERS,
        headers={"Idempotency-Key": key or f"adp-{capability}-{system_id}"},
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
    return hub.call(
        "POST",
        ROUTES,
        headers={"Idempotency-Key": key or f"rte-{capability}-{priority}"},
        json_body=body,
    )


def _resolve(query: str) -> Any:
    return hub.call("GET", f"{RESOLUTION}?{query}")


def _seed_routed(
    capability: str = "provisionDevice",
    operation: str = "provisionDevice",
    *,
    conditions: dict[str, str] | None = None,
    priority: int = 10,
    effective_from: str = "2026-12-01T00:00:00Z",
    effective_to: str | None = None,
) -> dict[str, dict[str, Any]]:
    _seed_system()
    cap = _create_capability(capability)
    assert cap.status == 201, cap.body
    adapter = _create_adapter(capability, "acme-fulfillment", operation)
    assert adapter.status == 201, adapter.body
    route = _create_route(
        capability,
        adapter.body["id"],
        conditions=conditions,
        priority=priority,
        effective_from=effective_from,
        effective_to=effective_to,
    )
    assert route.status == 201, route.body
    return {"capability": cap.body, "adapter": adapter.body, "route": route.body}


# ==========================================================================
# Migrations 0024-0029
# ==========================================================================


def test_hub_migrations_0024_to_0029_apply_in_order_and_rerun_is_noop() -> None:
    """Migrations ``0024``–``0029`` apply through the delivered runner in
    version order (29 total, 11 CREATE INDEX ASYNC jobs waited) and a re-run
    applies nothing (design §3.1; Global constraints)."""
    from galaxy_common.db import migrate
    from galaxy_common.testing import FakeExecutor

    conn = FakeExecutor(index_job_ids=[f"job-{i}" for i in range(11)])
    applied = migrate(conn, MIGRATIONS_DIR)
    # 0024..0029 are among the applied versions, ordered.
    assert len(applied) == 29
    assert applied[-6:] == [
        "0024_hub_capability",
        "0025_hub_capability_adapter",
        "0026_hub_capability_route",
        "0027_hub_capability_route_version",
        "0028_idx_hub_capability_adapter_capability",
        "0029_idx_hub_capability_route_window",
    ]
    assert len(conn.waited_jobs) == 11
    assert conn.rolled_back == []

    second = migrate(conn, MIGRATIONS_DIR, sleep=lambda _s: None)
    assert second == []  # idempotent re-run


# ==========================================================================
# CRUD, versioning/audit and idempotent replay
# ==========================================================================


def test_hub_capability_crud_versioning_audit_and_idempotent_replay() -> None:
    """Register capability/adapter/route, replay creates under the same key
    (original identity, one row/version), patch a route to version 2 with an
    audit record (actor + changedFields) while version 1 stays readable, and
    resolution then uses version 2."""
    _seed_system()
    # Capability create + read + paginated collection.
    cap = _create_capability("provisionDevice", key="cap-1")
    assert cap.status == 201, cap.body
    assert cap.headers.get("location") == cap.body["href"]
    read = hub.call("GET", f"{CAPABILITY}/{cap.body['id']}")
    assert read.status == 200 and read.body["name"] == "provisionDevice"
    collection = hub.call("GET", f"{CAPABILITY}?offset=0&limit=10")
    assert collection.headers.get("x-total-count") == "1"
    assert collection.headers.get("x-result-count") == "1"

    # Adapter create + same-key replay + different key.
    adapter = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice", key="adp-1"
    )
    assert adapter.status == 201, adapter.body
    replay = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice", key="adp-1"
    )
    assert replay.status == 201
    assert replay.body["id"] == adapter.body["id"]
    assert len(_rows("hub_capability_adapter")) == 1
    second = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice", key="adp-2"
    )
    assert second.status == 201 and second.body["id"] != adapter.body["id"]
    assert len(_rows("hub_capability_adapter")) == 2

    # Route create (version 1) + replay.
    route = _create_route(
        "provisionDevice",
        adapter.body["id"],
        conditions={"vendor": "ACME"},
        priority=10,
        effective_from="2026-12-01T00:00:00Z",
        key="rte-1",
    )
    assert route.status == 201, route.body
    assert route.body["version"] == 1
    route_id = route.body["id"]
    route_replay = _create_route(
        "provisionDevice",
        adapter.body["id"],
        conditions={"vendor": "ACME"},
        priority=10,
        effective_from="2026-12-01T00:00:00Z",
        key="rte-1",
    )
    assert route_replay.status == 201 and route_replay.body["id"] == route_id
    assert len(_rows("hub_capability_route")) == 1
    assert len(_rows("hub_capability_route_version")) == 1

    # Patch: adds region + effectiveTo → version 2 with audit record.
    patched = hub.call(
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
    versions = hub.call("GET", f"{ROUTES}/{route_id}/versions")
    assert versions.status == 200, versions.body
    by_version = {
        row["version"]: row for row in versions.body["capabilityRouteVersion"]
    }
    assert len(by_version) == 2
    assert by_version[1]["action"] == "created"
    assert by_version[1]["snapshot"]["conditions"] == {"vendor": "ACME"}
    assert by_version[2]["action"] == "updated"
    assert by_version[2]["actor"] == "engineer-contract-sub"
    assert sorted(by_version[2]["changedFields"]) == ["conditions", "effectiveTo"]

    # Resolution uses version 2: a region-only context no longer matches the
    # ACME-vendor rule; a matching context reports routingRuleVersion 2.
    matching = _resolve(
        "capability=provisionDevice&vendor=ACME&region=US&instant=2026-12-15T10:00:00Z"
    )
    assert matching.status == 200, matching.body
    assert matching.body["routingRuleId"] == route_id
    assert matching.body["routingRuleVersion"] == 2
    assert matching.body["adapterId"] == adapter.body["id"]


# ==========================================================================
# Resolution semantics: window, priority, default, absent attribute, fallback
# ==========================================================================


def test_hub_resolution_window_priority_default_and_absent_attribute() -> None:
    """Exact half-open effective window (``effectiveFrom`` inclusive,
    ``effectiveTo`` exclusive), smallest priority wins, zero-condition default
    rule matches any context and an absent context attribute never matches a
    declared condition (integration-hub › resolution is deterministic and
    context-based; › rules are effective-dated)."""
    _seed_system()
    assert _create_capability("activateService").status == 201
    adapter_a = _create_adapter(
        "activateService", "acme-fulfillment", "activateService"
    )
    adapter_b = _create_adapter(
        "activateService", "acme-fulfillment", "activateService"
    )
    assert adapter_a.status == 201 and adapter_b.status == 201

    # Priority 20: region-only rule; priority 5: region+vendor rule.
    assert (
        _create_route(
            "activateService",
            adapter_a.body["id"],
            conditions={"region": "US"},
            priority=20,
        ).status
        == 201
    )
    assert (
        _create_route(
            "activateService",
            adapter_b.body["id"],
            conditions={"region": "US", "vendor": "ACME"},
            priority=5,
        ).status
        == 201
    )

    # Smallest priority wins when both match.
    both = _resolve("capability=activateService&region=US&vendor=ACME")
    assert both.status == 200, both.body
    assert both.body["adapterId"] == adapter_b.body["id"]
    assert both.body["routingRuleId"] is not None

    # Absent vendor: the priority-5 rule declares vendor=ACME so it does not
    # match; the region-only rule (priority 20) matches.
    absent = _resolve("capability=activateService&region=US")
    assert absent.status == 200, absent.body
    assert absent.body["adapterId"] == adapter_a.body["id"]

    # Mismatching vendor: priority-5 rule does not match; region-only rule
    # still matches because it declares only region.
    mismatch = _resolve("capability=activateService&region=US&vendor=BETA")
    assert mismatch.status == 200, mismatch.body
    assert mismatch.body["adapterId"] == adapter_a.body["id"]

    # Default rule (zero conditions) matches any context.
    assert _create_capability("scheduleInstall").status == 201
    default_adapter = _create_adapter(
        "scheduleInstall", "acme-fulfillment", "provisionDevice"
    )
    assert default_adapter.status == 201
    assert (
        _create_route(
            "scheduleInstall", default_adapter.body["id"], conditions={}, priority=100
        ).status
        == 201
    )
    default = _resolve("capability=scheduleInstall&vendor=BETA")
    assert default.status == 200
    assert default.body["adapterId"] == default_adapter.body["id"]

    # Half-open effective window boundaries.
    assert _create_capability("provisionDevice").status == 201
    window_adapter = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice"
    )
    assert window_adapter.status == 201
    assert (
        _create_route(
            "provisionDevice",
            window_adapter.body["id"],
            conditions={"vendor": "BETA"},
            priority=10,
            effective_from="2027-01-01T00:00:00Z",
            effective_to="2028-01-01T00:00:00Z",
        ).status
        == 201
    )
    before = _resolve(
        "capability=provisionDevice&vendor=BETA&instant=2026-12-31T23:59:59Z"
    )
    assert before.status == 200 and before.body["adapterKind"] == "manual"
    at_start = _resolve(
        "capability=provisionDevice&vendor=BETA&instant=2027-01-01T00:00:00Z"
    )
    assert at_start.status == 200
    assert at_start.body["adapterId"] == window_adapter.body["id"]
    at_end = _resolve(
        "capability=provisionDevice&vendor=BETA&instant=2028-01-01T00:00:00Z"
    )
    assert at_end.status == 200 and at_end.body["adapterKind"] == "manual"


def test_hub_resolution_manual_fallback_is_per_capability() -> None:
    """A capability with no matching route resolves to its generic manual
    adapter (no adapter/rule/system/operation ids) without changing how other
    capabilities resolve for the same context (integration-hub › every
    capability has a generic manual adapter fallback)."""
    _seed_system()
    for name in ("provisionDevice", "activateService", "scheduleInstall"):
        assert _create_capability(name).status == 201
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

    provision = _resolve("capability=provisionDevice&vendor=GAMMA")
    assert provision.status == 200, provision.body
    assert provision.body["adapterKind"] == "manual"
    for absent in (
        "adapterId",
        "routingRuleId",
        "systemId",
        "operation",
        "completionMode",
    ):
        assert absent not in provision.body

    activate = _resolve("capability=activateService&vendor=GAMMA")
    assert activate.status == 200 and activate.body["adapterId"] == gamma.body["id"]
    schedule = _resolve("capability=scheduleInstall&vendor=GAMMA")
    assert schedule.status == 200 and schedule.body["adapterId"] == shared.body["id"]
    # The manual outcome did not alter the other results.
    again = _resolve("capability=activateService&vendor=GAMMA")
    assert again.body["adapterId"] == gamma.body["id"]


def test_hub_effective_date_takes_effect_without_deploy() -> None:
    """A scheduled routing rule takes effect at its effective instant with no
    deployment, and a new vendor is onboarded through adapter + routing
    configuration only (integration-hub › routing configuration changes take
    effect by effective date with no deployment)."""
    _seed_system()
    seed_system_b = hub.seed_system(
        hub.dsql(),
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
    assert seed_system_b["id"] == "vendor-b"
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
    resolved = _resolve(
        "capability=activateService&vendor=VENDOR-B&instant=2026-12-15T10:00:00Z"
    )
    assert resolved.status == 200, resolved.body
    assert resolved.body["adapterId"] == adapter.body["id"]
    assert resolved.body["systemId"] == "vendor-b"
    assert resolved.body["operation"] == "activateService"

    # Scheduled rule effective in the future: manual before, automated at/after.
    assert _create_capability("provisionDevice").status == 201
    provision = _create_adapter(
        "provisionDevice", "acme-fulfillment", "provisionDevice"
    )
    assert provision.status == 201
    assert (
        _create_route(
            "provisionDevice",
            provision.body["id"],
            conditions={"vendor": "BETA"},
            priority=10,
            effective_from="2027-01-01T00:00:00Z",
        ).status
        == 201
    )
    before = _resolve(
        "capability=provisionDevice&vendor=BETA&instant=2026-12-31T23:59:59Z"
    )
    assert before.status == 200 and before.body["adapterKind"] == "manual"
    at = _resolve("capability=provisionDevice&vendor=BETA&instant=2027-01-01T00:00:00Z")
    assert at.status == 200 and at.body["adapterId"] == provision.body["id"]


# ==========================================================================
# Side-effect-free resolution
# ==========================================================================


def test_hub_resolution_is_side_effect_free() -> None:
    """The resolution query changes no state, writes no outbox row, emits no
    event and calls no external target; repeated identical inputs return
    identical results with ``instant`` == ``resolvedAt`` (integration-hub ›
    resolution is queryable without side effects; Global constraints)."""
    setup = _seed_routed(
        capability="provisionDevice",
        conditions={"vendor": "ACME", "region": "US"},
    )
    before_route_rows = copy.deepcopy(_rows("hub_capability_route"))
    before_version_rows = copy.deepcopy(_rows("hub_capability_route_version"))
    before_sql = len(hub.dsql().executed)

    query = (
        "capability=provisionDevice&vendor=ACME&region=US&instant=2026-12-15T10:00:00Z"
    )
    first = _resolve(query)
    second = _resolve(query)
    assert first.status == second.status == 200
    assert first.body == second.body
    assert first.body["instant"] == "2026-12-15T10:00:00Z"
    assert first.body["resolvedAt"] == first.body["instant"]
    assert first.body["adapterKind"] == "automated"
    assert first.body["adapterId"] == setup["adapter"]["id"]
    assert first.body["routingRuleId"] == setup["route"]["id"]
    assert first.body["systemId"] == "acme-fulfillment"
    assert first.body["operation"] == "provisionDevice"
    assert first.body["completionMode"] == "sync"
    assert first.body["routingRuleVersion"] == 1

    # No state change and no writes in the resolution SQL.
    assert _rows("hub_capability_route") == before_route_rows
    assert _rows("hub_capability_route_version") == before_version_rows
    new_sql = [sql for sql, _ in hub.dsql().executed[before_sql:]]
    assert all(
        not sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for sql in new_sql
    ), f"resolution must not write: {new_sql}"
    assert _rows("hub_outbox") == []
    assert hub.poster().posts == []


# ==========================================================================
# Authorization, policy failure modes and F-2
# ==========================================================================


def test_hub_policy_allow_deny_raise_and_force_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Policy fakes allow / deny / raise: integrationEngineer creates and
    reads; CPM is denied 403 on create and read (seeded Cedar); VP outage and
    the test-only ``GALAXY_POLICY_FORCE_FAIL`` toggle fail closed 503 with a
    failed audit; nothing is stored on rejection (integration-hub ›
    authorization; threat-model V-2)."""
    _seed_system()
    # Healthy allow: engineer creates and reads.
    created = _create_capability("activateService", key="allow-cap")
    assert created.status == 201, created.body
    assert hub.call("GET", CAPABILITY).status == 200

    # Seeded Cedar: CPM denied on write and read.
    hub.set_caller(hub.PM_CALLER)
    hub.set_policy("seeded")
    denied_write = _create_adapter(
        "activateService", "acme-fulfillment", "activateService", key="denied-adp"
    )
    _assert_tmf_error(denied_write, 403)
    denied_read = hub.call("GET", CAPABILITY)
    _assert_tmf_error(denied_read, 403)
    assert len(_rows("hub_capability_adapter")) == 0
    audits = _rows("identity_audit_entry")
    assert any(
        a["outcome"] == "denied" and a["actor"] == "pm-contract-sub" for a in audits
    )

    # VP outage → 503 + failed audit.
    hub.set_caller(hub.INTEGRATION_ENGINEER_CALLER)
    hub.set_policy("unavailable")
    outage = hub.call("GET", CAPABILITY)
    _assert_tmf_error(outage, 503, "PolicyServiceUnavailable")
    audits = _rows("identity_audit_entry")
    assert audits[-1]["outcome"] == "failed"
    assert audits[-1]["action"] == "request.unavailable"

    # Test-only force-fail toggle → 503 PolicyServiceUnavailable.
    hub.set_policy("allow")
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    forced = _create_capability("forceFailCap", key="force-fail")
    _assert_tmf_error(forced, 503, "PolicyServiceUnavailable")
    assert all(row["name"] != "forceFailCap" for row in _rows("hub_capability"))


def test_hub_F2_unauthorized_crafted_query_is_403_before_404(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F-2 regression: an authenticated but unauthorized caller sending a
    crafted or over-long capability query gets 403 before any 404 existence
    disclosure; no unvalidated value reaches the Cedar resource id, the audit
    target or the logs; an authorized caller sending a malformed name gets a
    400 naming ``capability`` (threat-model F-2, Review focus)."""
    hub.set_caller(hub.PM_CALLER)
    hub.set_policy("seeded")
    crafted = "x" * 400 + ";drop table hub_capability"
    before_sql = len(hub.dsql().executed)
    with caplog.at_level(logging.WARNING):
        result = _resolve(f"capability={crafted}")
    _assert_tmf_error(result, 403, "Forbidden")
    # No capability lookup ran before the deny.
    new_sql = [sql for sql, _ in hub.dsql().executed[before_sql:]]
    assert all("hub_capability" not in sql for sql in new_sql)
    # The audit target is bounded to the resource type, not the crafted value.
    audit = _rows("identity_audit_entry")
    assert len(audit) == 1
    assert audit[0]["outcome"] == "denied"
    assert audit[0]["target"] == "Capability"
    assert len(audit[0]["target"]) <= 64
    assert crafted not in str(audit)
    # The Cedar request carried the collection decision resource, not the value.
    last_call = hub.policy_calls()[-1]
    assert last_call["resource"]["entityType"] == "Capability"
    assert last_call["resource"]["entityId"] == "collection"
    assert crafted not in str(last_call["resource"])
    # The crafted value is not in any captured log record.
    for record in caplog.records:
        assert crafted not in str(getattr(record, "target", ""))
        assert crafted not in record.getMessage()

    # Authorized caller with malformed capability name → 400 naming capability.
    hub.set_caller(hub.INTEGRATION_ENGINEER_CALLER)
    hub.set_policy("allow")
    malformed = _resolve("capability=Activate%20Service")
    _assert_tmf_error(malformed, 400, "InvalidInput")
    assert "capability" in str(malformed.body)


def test_hub_F2_path_id_is_bounded_for_authorization() -> None:
    """F-2 regression: a crafted/over-long path id is never passed as the
    Cedar ``resource_id`` or audit target on an item read (threat-model F-2)."""
    hub.set_caller(hub.PM_CALLER)
    hub.set_policy("seeded")
    crafted = "z" * 400
    result = hub.call("GET", f"{ROUTES}/{crafted}")
    _assert_tmf_error(result, 403)
    last_call = hub.policy_calls()[-1]
    assert last_call["resource"]["entityType"] == "CapabilityRoute"
    assert last_call["resource"]["entityId"] == "collection"
    assert crafted not in str(last_call["resource"])
    audit = _rows("identity_audit_entry")
    assert audit[-1]["target"] == "CapabilityRoute"
    assert crafted not in str(audit)


def test_hub_error_matrix_401_404_409_and_validation() -> None:
    """Missing token 401; unknown ids 404; duplicate capability/priority 409;
    invalid configuration 400 — all TMF-shaped and nothing stored on rejection
    (integration-hub › validation; › vocabulary registry)."""
    _seed_system()
    # Missing token → 401.
    _assert_tmf_error(hub.call("GET", CAPABILITY, headers={"Authorization": ""}), 401)
    # Unknown ids → 404.
    _assert_tmf_error(hub.call("GET", f"{CAPABILITY}/cap-does-not-exist"), 404)
    _assert_tmf_error(
        hub.call(
            "GET",
            f"{CAPABILITY}/1a2b3c4d-0000-4000-8000-00000000dead",
        ),
        404,
    )
    # Invalid capability name → 400 naming the value, nothing stored.
    invalid = _create_capability("Activate Service", key="bad-name")
    _assert_tmf_error(invalid, 400)
    assert "Activate Service" in str(invalid.body)
    assert _rows("hub_capability") == []

    # Duplicate capability name → 409; one row.
    assert _create_capability("activateService", key="dup-1").status == 201
    dup = _create_capability("activateService", key="dup-2")
    _assert_tmf_error(dup, 409, "StateConflict")
    assert len(_rows("hub_capability")) == 1

    # Invalid route window → 400 naming effectiveTo, nothing stored.
    adapter = _create_adapter("activateService", "acme-fulfillment", "activateService")
    assert adapter.status == 201
    bad_window = _create_route(
        "activateService",
        adapter.body["id"],
        priority=1,
        effective_from="2026-12-01T00:00:00Z",
        effective_to="2026-11-01T00:00:00Z",
        key="bad-window",
    )
    _assert_tmf_error(bad_window, 400)
    assert "effectiveTo" in str(bad_window.body)
    assert _rows("hub_capability_route") == []
