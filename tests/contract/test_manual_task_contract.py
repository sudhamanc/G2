"""Contract tests: the orchestration ``manualTask`` surface and capability
routing on the orchestration API vs ``contracts/openapi/orchestration.yaml``
1.2.0 (add-capability-registry, tasks 5.1/5.4).

Two layers, the ``test_orchestration_contract.py`` pattern:

1. **Schemathesis conformance** over the three new operations
   (``GET /manualTask``, ``GET /manualTask/{id}``,
   ``POST /manualTask/{id}/completion``) driven through the real
   ``orchestration.router.handler`` via the WSGI harness
   (``orchestration_wsgi.py``);
2. **Pinned explicit cases** the generated requests cannot guarantee:
   ``ManualTask`` shapes (no ``completionData`` on the resource), the
   401/403/404/409/400/503 matrix, paging headers, ``fields=`` allow-lists,
   ``Idempotency-Key`` required + replay, the single completed event without
   the completion data value, resolved routing on ``job`` reads, the contract
   ``AuditEntityType`` ``manualTask`` vocabulary, the sync plan build with an
   unregistered capability (400 naming it, no plan/outbox) and hub outage (503,
   no plan/outbox).

Every test maps to an ``orchestration`` spec-delta scenario (see
``openspec/changes/add-capability-registry/factory/test-report.md``).

Run (from the repository root; schemathesis is ephemeral)::

    uv run --with schemathesis pytest tests/contract/test_manual_task_contract.py -q
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from orchestration_wsgi import (
    ITEM_B_ID,
    ITEM_C_ID,
    ITEM_ID,
    MANUAL_TASK_ID,
    PATTERN_ID,
    PM_CALLER,
    SERVICE_ORDER_ID,
    SPEC_ID,
    call,
    caller_injection,
    catalog,
    dsql,
    hub,
    idempotency_table_env,
    published_envelopes,
    reset_harness,
    seed_manual_task,
    seed_product_order,
    set_caller,
    set_policy,
    upstream,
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

BASE = "/tmf-api/processFlowManagement/v4"
MANUAL_TASKS = f"{BASE}/manualTask"
TRIGGER = f"{BASE}/planBuildingTrigger"
JOBS = f"{BASE}/job"

CONTRACT = (
    Path(__file__).resolve().parents[2] / "contracts" / "openapi" / "orchestration.yaml"
).read_text()


# --------------------------------------------------------------------------
# Fixtures (the test_orchestration_contract.py pattern)
# --------------------------------------------------------------------------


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


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-orch-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> Any:
    reset_harness()
    _clear_idempotency_table()
    with caller_injection():
        yield


_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


from orchestration_wsgi import app as _app

schema = schemathesis.openapi.from_wsgi("/openapi.json", _app).include(
    path_regex=r"^/(?:tmf-api/processFlowManagement/v4/)?manualTask(/|$)"
)


@parametrize(orchestration_manual_task=schema)
def test_orchestration__manual_task__conforms_to_contract(case) -> None:
    """Every generated request against the three manualTask operations answers
    per the OpenAPI contract (declared status, content type, TMF ``Error``
    shape on failures, ``ManualTask`` schema on successes). The harness injects
    no bearer for generated cases, so the deployed 401 ``MissingToken`` path is
    exercised for every operation; ``positive_data_acceptance`` is excluded for
    the delivered orchestration contract reason (generated ids are unknown and
    the completion body is domain-validated)."""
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


def _outbox_rows() -> list[dict[str, Any]]:
    return list(dsql().tables.get("orchestration_outbox", []))


def _clear_outbox() -> None:
    dsql().tables["orchestration_outbox"] = []


def _state_events(state: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in _outbox_rows():
        envelope = row.get("payload") or {}
        if envelope.get("type") != "galaxy.orchestration.PlanItemStateChangeEvent":
            continue
        plan_item = ((envelope.get("data") or {}).get("event") or {}).get(
            "planItem"
        ) or {}
        if state is not None and plan_item.get("state") != state:
            continue
        out.append(envelope)
    return out


def _complete(
    task_id: str = MANUAL_TASK_ID,
    *,
    body: Any = None,
    key: str | None = "key-7",
    headers: dict[str, str] | None = None,
) -> Any:
    all_headers: dict[str, str | None] = {}
    if key is not None:
        all_headers["Idempotency-Key"] = key
    if headers is not None:
        all_headers.update(headers)
    return call(
        "POST",
        f"{MANUAL_TASKS}/{task_id}/completion",
        headers=all_headers,
        json_body=body
        if body is not None
        else {"completionData": {"serialNumber": "SN-12345"}},
    )


def _capability_pattern(
    *,
    capability: str = "provisionDevice",
    version: int = 1,
    step_id: str = "activate",
    name: str | None = None,
    jeopardy_after: str = "P7D",
) -> Any:
    from orchestration_wsgi import resolved_pattern

    step: dict[str, Any] = {
        "id": step_id,
        "kind": "callSystem",
        "capability": capability,
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT30S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT15M",
        },
        "timeout": "P10D",
        "jeopardyAfter": jeopardy_after,
        "ponr": False,
    }
    if name is not None:
        step["name"] = name
    return resolved_pattern(pattern_id=PATTERN_ID, version=version, steps=[step])


def _configure_plan_build(
    *,
    capability: str = "provisionDevice",
    vendor: str = "ACME",
    country: str = "US",
    product_order_item_id: str = "poi-1",
) -> None:
    """Wire the harness fakes for a capability-target sync plan build."""
    from orchestration_wsgi import service_order, service_order_item

    # Clear the seeded default plan so the trigger builds a fresh one.
    dsql().tables["orchestration_plan"] = []
    dsql().tables["orchestration_plan_item"] = []
    _clear_outbox()
    catalog().spec_refs[SPEC_ID] = PATTERN_ID
    catalog().patterns[PATTERN_ID] = _capability_pattern(capability=capability)
    upstream().orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(
                spec_id=SPEC_ID,
                sites=["site-a"],
                characteristics={"vendor": vendor, "country": country},
                product_order_item_id=product_order_item_id,
            )
        ],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    seed_product_order(
        item_id=product_order_item_id, product_specification_id="ps-sdwan-100"
    )


def _trigger(key: str = "k-cap-trigger") -> Any:
    return call(
        "POST",
        TRIGGER,
        headers={"Idempotency-Key": key},
        json_body={"serviceOrderId": SERVICE_ORDER_ID},
    )


# ==========================================================================
# Contract surface and shapes
# ==========================================================================


def test_manual_task__every_operation_requires_a_token() -> None:
    """GET /manualTask, GET /manualTask/{id} and POST /manualTask/{id}/completion
    each answer a missing bearer with a TMF-shaped 401 (orchestration › Manual
    task completion commands are validated, authorized and idempotent)."""
    _assert_tmf_error(call("GET", MANUAL_TASKS, headers={"Authorization": None}), 401)
    _assert_tmf_error(
        call(
            "GET", f"{MANUAL_TASKS}/{MANUAL_TASK_ID}", headers={"Authorization": None}
        ),
        401,
    )
    _assert_tmf_error(
        call(
            "POST",
            f"{MANUAL_TASKS}/{MANUAL_TASK_ID}/completion",
            headers={"Authorization": None, "Idempotency-Key": "key-7"},
            json_body={"completionData": {"serialNumber": "SN-1"}},
        ),
        401,
    )


def test_manual_task__contract_security_and_manual_task_shapes() -> None:
    """The contract declares the global bearer security scheme; ``ManualTask``
    carries no ``completionData`` (it lives only on the plan item);
    ``ManualTaskCompletion`` is closed and requires ``completionData``;
    ``AuditEntityType`` includes ``manualTask``; ``Job`` exposes the resolved
    capability fields (Global constraints; orchestration contract 1.2.0)."""
    doc = yaml.safe_load(CONTRACT)
    assert doc.get("security") == [{"bearerJWT": []}]
    assert "bearerJWT" in doc["components"]["securitySchemes"]
    for path in ("/manualTask", "/manualTask/{id}", "/manualTask/{id}/completion"):
        for method, operation in doc["paths"][path].items():
            if method in ("get", "post", "patch"):
                assert operation.get("security", doc["security"]) == [{"bearerJWT": []}]

    schemas = doc["components"]["schemas"]
    task_schema = schemas["ManualTask"]
    assert "completionData" not in task_schema["properties"], (
        "ManualTask must never carry completionData"
    )
    assert "completionData" not in task_schema["required"]
    assert set(task_schema["properties"]["state"]["enum"]) == {
        "open",
        "completed",
        "cancelled",
    }
    completion = schemas["ManualTaskCompletion"]
    assert completion["additionalProperties"] is False
    assert completion["required"] == ["completionData"]
    assert completion["properties"]["completionData"]["minProperties"] == 1
    assert completion["properties"]["completionData"]["maxProperties"] == 100

    assert "manualTask" in schemas["AuditEntityType"]["enum"]
    assert set(schemas["AuditEntityType"]["enum"]) == {"plan", "planItem", "manualTask"}

    job_props = schemas["Job"]["properties"]
    for field in (
        "capability",
        "adapterKind",
        "adapterId",
        "routingRuleId",
        "systemId",
        "operation",
        "manualTaskId",
        "completionData",
    ):
        assert field in job_props, f"Job schema lost {field}"


def test_manual_task__audit_vocabulary_includes_manual_task() -> None:
    """The shared audit vocabulary (py-common ``ORCHESTRATION_ENTITY_TYPES``)
    and the contract's ``AuditEntityType`` stay in lock-step on ``manualTask``
    (task 1.2; threat-model V-10)."""
    from galaxy_common.audit import ORCHESTRATION_ENTITY_TYPES

    assert "manualTask" in ORCHESTRATION_ENTITY_TYPES
    doc = yaml.safe_load(CONTRACT)
    assert set(doc["components"]["schemas"]["AuditEntityType"]["enum"]) == set(
        ORCHESTRATION_ENTITY_TYPES
    )


def test_manual_task__list_reads_paging_fields_and_validation() -> None:
    """Collections are paginated with ``X-Total-Count``/``X-Result-Count``,
    support the ``state``/``orderId``/``capability`` filters and the
    ``fields=`` allow-list (identity fields kept, unknown attribute → 400);
    an invalid filter value is a 400 (orchestration › Resolved capability
    routing is exposed on plan-item reads; Global constraints TMF630)."""
    seed_manual_task(dsql())
    list_all = call("GET", MANUAL_TASKS)
    assert list_all.status == 200, list_all.body
    assert list_all.headers.get("x-total-count") == "1"
    assert list_all.headers.get("x-result-count") == "1"
    task = (
        list_all.body[0]
        if isinstance(list_all.body, list)
        else list_all.body["manualTask"][0]
    )
    assert task["id"] == MANUAL_TASK_ID
    assert task["capability"] == "provisionDevice"
    assert task["state"] == "open"
    assert "completionData" not in task

    filtered = call(
        "GET",
        f"{MANUAL_TASKS}?state=open&orderId=a1b2c3d4-0000-4000-8000-000000000001"
        "&capability=provisionDevice",
    )
    assert filtered.status == 200, filtered.body
    assert filtered.headers.get("x-total-count") == "1"

    projected = call("GET", f"{MANUAL_TASKS}?fields=capability")
    assert projected.status == 200, projected.body
    projected_task = (
        projected.body[0]
        if isinstance(projected.body, list)
        else projected.body["manualTask"][0]
    )
    assert projected_task["capability"] == "provisionDevice"
    assert {"id", "href", "@type", "state"} <= set(projected_task)

    _assert_tmf_error(call("GET", f"{MANUAL_TASKS}?fields=bogus"), 400)
    _assert_tmf_error(call("GET", f"{MANUAL_TASKS}?state=invalid"), 400)
    _assert_tmf_error(call("GET", f"{MANUAL_TASKS}?capability=Not%20Valid"), 400)
    _assert_tmf_error(call("GET", f"{MANUAL_TASKS}?limit=101"), 400)


def test_manual_task__retrieve_shape_and_unknown_id_404() -> None:
    """``GET /manualTask/{id}`` returns the ``ManualTask`` shape with no
    ``completionData``; an unknown or malformed id is a TMF 404 (orchestration
    › Manual fallback runs a capability as a manual task)."""
    seed_manual_task(dsql(), characteristics=[{"name": "model", "value": "X100"}])
    got = call("GET", f"{MANUAL_TASKS}/{MANUAL_TASK_ID}")
    assert got.status == 200, got.body
    assert got.body["id"] == MANUAL_TASK_ID
    assert got.body["@type"] == "ManualTask"
    assert got.body["state"] == "open"
    assert got.body["capability"] == "provisionDevice"
    assert got.body["planItemId"] == ITEM_B_ID
    assert got.body["characteristics"] == [{"name": "model", "value": "X100"}]
    assert "completionData" not in got.body

    _assert_tmf_error(call("GET", f"{MANUAL_TASKS}/{uuid.uuid4()}"), 404)
    _assert_tmf_error(call("GET", f"{MANUAL_TASKS}/not-a-uuid"), 404)


def test_manual_task__authorization_matrix_403_503_and_allow() -> None:
    """A customer project manager is denied 403 on reads and completion (TMF
    shaped); a policy outage is a fail-closed 503; order operations may read
    and complete (orchestration › Manual task completion commands are
    validated, authorized and idempotent)."""
    seed_manual_task(dsql())
    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    _assert_tmf_error(call("GET", MANUAL_TASKS), 403)
    _assert_tmf_error(call("GET", f"{MANUAL_TASKS}/{MANUAL_TASK_ID}"), 403)
    _assert_tmf_error(_complete(key="pm-key"), 403)
    task = dsql().tables["orchestration_manual_task"][0]
    assert task["state"] == "open"

    set_policy(raises=RuntimeError("VP unavailable"))
    _assert_tmf_error(call("GET", MANUAL_TASKS), 503, "PolicyServiceUnavailable")
    # reset_harness recreates the healthy fakes (allow policy, order-operations
    # caller) and re-seeds the default inventory.
    reset_harness()

    # Default order-operations caller succeeds on reads.
    original = seed_manual_task(dsql())
    read = call("GET", f"{MANUAL_TASKS}/{original['id']}")
    assert read.status == 200, read.body


def test_manual_task__completion_validation_and_idempotent_replay() -> None:
    """Missing ``Idempotency-Key`` → 400 ``MissingIdempotencyKey``; missing or
    empty ``completionData`` → 400; unknown task → 404; valid completion → 200
    ``completed`` recording data on the item; a same-key replay returns the
    original 200 with no second event; a new key on a completed task → 409;
    the completed event payload never contains the completion data value
    (orchestration › Manual task completion captures completion data and
    advances the plan; › commmands are validated, authorized and idempotent)."""
    seed_manual_task(dsql())
    sentinel = "SN-SENTINEL-9x7"

    # Missing Idempotency-Key.
    _assert_tmf_error(
        _complete(key=None, body={"completionData": {"serialNumber": sentinel}}),
        400,
        "MissingIdempotencyKey",
    )

    # Missing / empty completionData.
    _assert_tmf_error(_complete(key="k-missing1", body={}), 400)
    _assert_tmf_error(_complete(key="k-missing2", body={"completionData": {}}), 400)

    # Unknown task id → 404.
    _assert_tmf_error(_complete(task_id=str(uuid.uuid4()), key="k-404"), 404)

    # Valid completion.
    first = _complete(key="key-7", body={"completionData": {"serialNumber": sentinel}})
    assert first.status == 200, first.body
    assert first.body["state"] == "completed"
    assert first.body["completedBy"] == "ops-contract-sub"
    assert "completionData" not in first.body
    assert sentinel not in json.dumps(first.body)
    completed_events = _state_events("completed")
    assert len(completed_events) == 1
    assert completed_events[0]["subject"] == ITEM_B_ID
    assert sentinel not in json.dumps(completed_events)
    item = next(
        row
        for row in dsql().tables["orchestration_plan_item"]
        if row["id"] == ITEM_B_ID
    )
    assert item["state"] == "completed"
    assert item["completion_data"] == {"serialNumber": sentinel}

    # Same-key replay returns the original 200 with no second event.
    replay = _complete(key="key-7", body={"completionData": {"serialNumber": sentinel}})
    assert replay.status == 200
    assert replay.body["id"] == first.body["id"]
    assert len(_state_events("completed")) == 1

    # A new key on an already-completed task is a 409 with nothing published.
    before_outbox = len(_outbox_rows())
    conflict = _complete(key="key-8", body={"completionData": {"serialNumber": "SN-2"}})
    _assert_tmf_error(conflict, 409, "StateConflict")
    assert len(_outbox_rows()) == before_outbox


def test_manual_task__job_reads_report_resolved_routing_and_completion_data() -> None:
    """Resolved capability routing is exposed on plan-item reads: the manual
    item reports capability/adapterKind/manualTaskId with no adapter ids, the
    automated item reports its adapter chain, the fixed-system item reports no
    capability, and completionData is returned only by the authorized job read
    (orchestration › Resolved capability routing is exposed on plan-item
    reads)."""
    # Seed a manual task and stamp its item; then complete the task to record
    # completionData on the item.
    seed_manual_task(dsql(), plan_item_id=ITEM_B_ID)
    task = _complete(
        key="key-7", body={"completionData": {"serialNumber": "SN-READ-1"}}
    )
    assert task.status == 200, task.body

    manual_job = call("GET", f"{JOBS}/{ITEM_B_ID}")
    assert manual_job.status == 200, manual_job.body
    assert manual_job.body["capability"] == "provisionDevice"
    assert manual_job.body["adapterKind"] == "manual"
    assert manual_job.body["manualTaskId"] == MANUAL_TASK_ID
    assert "adapterId" not in manual_job.body
    assert "routingRuleId" not in manual_job.body
    assert "systemId" not in manual_job.body
    assert "operation" not in manual_job.body
    assert manual_job.body["completionData"] == {"serialNumber": "SN-READ-1"}
    assert manual_job.body["state"] == "completed"

    # Stamp the fixed-system item (ITEM_ID) keeps no capability.
    fixed_job = call("GET", f"{JOBS}/{ITEM_ID}")
    assert fixed_job.status == 200, fixed_job.body
    assert "capability" not in fixed_job.body
    assert "adapterKind" not in fixed_job.body

    # Stamp an automated item on ITEM_C_ID (pending) and read it.
    for item in dsql().tables["orchestration_plan_item"]:
        if item["id"] == ITEM_C_ID:
            item.update(
                {
                    "capability_name": "activateService",
                    "adapter_kind": "automated",
                    "adapter_id": "ca-acme-activate",
                    "routing_rule_id": "route-1",
                    "resolved_system_id": "acme-fulfillment",
                    "resolved_operation": "activateService",
                    "resolved_completion_mode": "callback",
                    "resolved_at": "2026-12-15T00:00:00Z",
                }
            )
    automated_job = call("GET", f"{JOBS}/{ITEM_C_ID}")
    assert automated_job.status == 200, automated_job.body
    assert automated_job.body["capability"] == "activateService"
    assert automated_job.body["adapterKind"] == "automated"
    assert automated_job.body["adapterId"] == "ca-acme-activate"
    assert automated_job.body["routingRuleId"] == "route-1"
    assert automated_job.body["systemId"] == "acme-fulfillment"
    assert automated_job.body["operation"] == "activateService"


# ==========================================================================
# Capability plan build at the contract level
# ==========================================================================


def test_manual_task__sync_plan_build_unregistered_capability_is_400_naming_it() -> (
    None
):
    """Scenario: The synchronous trigger rejects an unregistered capability
    with a 400 naming it — no plan stored and no OrchestrationPlanCreateEvent
    published (orchestration › Plan building rejects unregistered
    capabilities and resolves deterministically)."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _configure_plan_build(capability="teleportCustomer")
    hub().raise_on_resolve = {
        "teleportCustomer": TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownCapability",
            message="capability 'teleportCustomer' is not registered in the integration hub",
        )
    }
    result = _trigger(key="k-unknown-cap")
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "UnknownCapability"
    assert "teleportCustomer" in json.dumps(result.body)
    assert dsql().tables.get("orchestration_plan", []) == []
    assert dsql().tables.get("orchestration_plan_item", []) == []
    assert _outbox_rows() == []
    assert published_envelopes() == []


def test_manual_task__sync_plan_build_hub_outage_is_503_without_partial_plan() -> None:
    """A hub outage during plan build fails closed: 503
    ``DependencyUnavailable``, no plan, no outbox row, no event (Review focus:
    hub unreachable during plan build)."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _configure_plan_build(capability="activateService")
    hub().raise_on_resolve = {
        "*": TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="DependencyUnavailable",
            message="Integration hub resolution is unavailable; retry the trigger",
        )
    }
    result = _trigger(key="k-hub-outage")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "DependencyUnavailable"
    assert dsql().tables.get("orchestration_plan", []) == []
    assert dsql().tables.get("orchestration_plan_item", []) == []
    assert _outbox_rows() == []
    assert published_envelopes() == []


def test_manual_task__sync_plan_build_pins_resolved_routing_on_items() -> None:
    """Scenario: An automated capability call resolves by order context — the
    plan item records capability, adapter kind, adapter id, routing-rule id,
    system id and operation; a manual outcome pins ``manual`` with no adapter
    ids; fixed-system steps keep NULL pinned columns (orchestration ›
    Capability call steps resolve to an adapter at plan-item creation)."""
    from orchestration.hub_client import ResolutionOutcome

    _configure_plan_build(capability="activateService")
    outcome = ResolutionOutcome(
        capability="activateService",
        instant="2026-12-15T10:00:00Z",
        resolved_at="2026-12-15T10:00:00Z",
        adapter_kind="automated",
        adapter_id="ca-acme-activate",
        routing_rule_id="route-1",
        routing_rule_version=1,
        system_id="acme-fulfillment",
        operation="activateService",
        completion_mode="callback",
    )
    hub().resolution_outcomes["activateService"] = outcome
    result = _trigger(key="k-cap-build")
    assert result.status == 200, result.body
    assert result.body["state"] == "active"
    items = dsql().tables["orchestration_plan_item"]
    assert len(items) == 1
    row = items[0]
    assert row["capability_name"] == "activateService"
    assert row["adapter_kind"] == "automated"
    assert row["adapter_id"] == "ca-acme-activate"
    assert row["routing_rule_id"] == "route-1"
    assert row["resolved_system_id"] == "acme-fulfillment"
    assert row["resolved_operation"] == "activateService"
    assert row["resolved_completion_mode"] == "callback"
    assert row["resolved_at"] is not None
    # One resolution call carried the derived order context and one instant.
    assert len(hub().resolutions) == 1
    call_ = hub().resolutions[0]
    assert call_["capability"] == "activateService"
    assert call_["context"] == {
        "customerId": "cust-1",
        "productSpecificationId": "ps-sdwan-100",
        "region": "US",
        "vendor": "ACME",
    }
    assert call_["instant"].endswith("Z")

    # The job read reports the pinned routing.
    job = call("GET", f"{JOBS}/{row['id']}")
    assert job.status == 200, job.body
    assert job.body["capability"] == "activateService"
    assert job.body["adapterKind"] == "automated"
    assert job.body["adapterId"] == "ca-acme-activate"
    assert job.body["routingRuleId"] == "route-1"
    assert job.body["systemId"] == "acme-fulfillment"
    assert job.body["operation"] == "activateService"
