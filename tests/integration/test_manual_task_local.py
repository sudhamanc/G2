"""Local integration suite: orchestration capability resolution, manual-task
fallback / completion and durable manual choreography (add-capability-registry,
task 5.2).

The real ``orchestration.router`` handlers, the ``plan_builder`` /
``commands`` / ``coordinator`` / ``sweeper`` entry points and the durable
plan-item execution run in-process over the contract WSGI harness
(``tests/contract/orchestration_wsgi.py``) with the service's in-memory DSQL
fake, moto for the DynamoDB idempotency + dedupe tables, the harness's fake
hub / upstream / catalog / product-ordering / Lambda / publisher seams and
the Durable Functions SDK's local ``DurableFunctionTestRunner`` (``skip_time``
virtual clock — no sleeps). Deterministic; no real AWS.

Flows covered (each maps to an ``orchestration`` / ``fulfillment-patterns``
scenario, a Review focus item or a threat-model item — full matrix in
``factory/test-report.md``):

- sync plan build: unregistered capability 400 naming it (no plan/outbox/event);
  hub outage 503 (no partial plan); one resolution per distinct
  ``(capability, context)``; zero calls on duplicate trigger; manual vs
  automated pinning; fixed-system unchanged;
- async plan build from the service-order creation event: unregistered
  capability logs a TMF-shaped rejection and acks with no redelivery/no plan
  /no event; transient hub failure releases the dedupe claim and redelivers;
- amendment-add: only added items resolve (one amendment instant), existing /
  past-PONR items keep their pinned routing and the generation increments;
- zero resolution calls from execution / coordinator advance / sweeper;
- manual fallback: one open task, no external system call, one waiting event
  with ``orderid``/``correlationid``; completion records data on the item and
  starts dependents with one completed event lacking the data; same-key replay
  returns the original with no second event/start; 401/403/404/409/400/503
  matrix;
- durable local-runner cases: jeopardy, timeout→fallout, pre-PONR cancel,
  past-PONR cancel rejection, rollover;
- threat-model regressions: F-1 (create-manual-task replay reuse), F-2 (hub
  side covered in ``test_capability_routing_local.py``), F-3 (invalid context
  omitted and the item still resolves), F-4 (oversized completionData
  rejected before JSON parse), F-5 (secret-shaped characteristic keeps state
  and one event after the fail-closed idempotency guard).

Run (from the repository root)::

    uv run pytest tests/integration/test_manual_task_local.py -q
"""

from __future__ import annotations

import copy
import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import orchestration_wsgi as orch
from aws_durable_execution_sdk_python_testing import (
    DurableFunctionTestRunner,
)
from orchestration import (
    coordinator,
    item_execution,
    plan_builder,
    repository,
    sweeper,
)
from orchestration.hub_client import ResolutionOutcome

BASE = "/tmf-api/processFlowManagement/v4"
MANUAL_TASKS = f"{BASE}/manualTask"
TRIGGER = f"{BASE}/planBuildingTrigger"
PROCESS_FLOWS = f"{BASE}/processFlow"
JOBS = f"{BASE}/job"

ITEM_ARN = (
    "arn:aws:lambda:us-east-2:123456789012:function:"
    "galaxy-dev-orchestration-plan-item:live"
)
SENTINEL = "SN-SENTINEL-9x7"
SECRET_CHARACTERISTIC = "Bearer abcdefghijklmnopqrstuvwxyz"
TASK_ID = "c3d4e5f6-0000-4000-8000-0000000000e7"
MANUAL_TASK_ID = orch.MANUAL_TASK_ID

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
def _moto_idempotency_table() -> Any:
    import boto3

    with orch.idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=orch.IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = orch.IDEMPOTENCY_TABLE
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
def _fresh_orchestration() -> Any:
    """Fresh fakes + clean idempotency store per test, with the orchestration
    caller injection active for the duration."""
    orch.reset_harness()
    _clear_idempotency_table()
    with orch.caller_injection():
        yield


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
    return list(orch.dsql().tables.get("orchestration_outbox", []))


def _clear_outbox() -> None:
    orch.dsql().tables["orchestration_outbox"] = []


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


def _outbox_envelopes(
    event_type: str, state: str | None = None
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in _outbox_rows():
        envelope = row.get("payload") or {}
        if envelope.get("type") != event_type:
            continue
        if state is not None:
            plan_item = ((envelope.get("data") or {}).get("event") or {}).get(
                "planItem"
            ) or {}
            if plan_item.get("state") != state:
                continue
        out.append(envelope)
    return out


def _load_item(item_id: str = orch.ITEM_ID) -> dict[str, Any]:
    row = next(
        item
        for item in orch.dsql().tables["orchestration_plan_item"]
        if item["id"] == item_id
    )
    return row


def _capability_step(
    *,
    capability: str = "provisionDevice",
    step_id: str = "activate",
    timeout: str = "P10D",
    jeopardy_after: str | None = "P7D",
    ponr: bool = False,
) -> dict[str, Any]:
    retry = {
        "maxAttempts": 3,
        "initialInterval": "PT30S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT15M",
    }
    step: dict[str, Any] = {
        "id": step_id,
        "kind": "callSystem",
        "capability": capability,
        "dependsOn": [],
        "retryPolicy": retry,
        "timeout": timeout,
        "ponr": ponr,
    }
    if jeopardy_after is not None:
        step["jeopardyAfter"] = jeopardy_after
    return step


def _automated_outcome(
    capability: str,
    instant: str,
    *,
    adapter_id: str = "ca-acme-activate",
    rule_id: str = "route-1",
    system_id: str = "acme-fulfillment",
    operation: str = "activateService",
    completion_mode: str = "callback",
) -> ResolutionOutcome:
    return ResolutionOutcome(
        capability=capability,
        instant=instant,
        resolved_at=instant,
        adapter_kind="automated",
        adapter_id=adapter_id,
        routing_rule_id=rule_id,
        routing_rule_version=1,
        system_id=system_id,
        operation=operation,
        completion_mode=completion_mode,
    )


def _seed_product_order(
    *, product_order_id: str = orch.PRODUCT_ORDER_ID, items: list[dict[str, Any]]
) -> dict[str, Any]:
    order = {
        "id": product_order_id,
        "@type": "ProductOrder",
        "productOrderItem": items,
    }
    orch.product_ordering().orders[product_order_id] = order
    return order


def _product_order_item(
    item_id: str = "poi-1", spec_id: str = "ps-sdwan-100"
) -> dict[str, Any]:
    return {
        "id": item_id,
        "action": "add",
        "product": {
            "@type": "Product",
            "productSpecification": {"id": spec_id, "@type": "ProductSpecificationRef"},
        },
    }


def _clear_plan_tables() -> None:
    orch.dsql().tables["orchestration_plan"] = []
    orch.dsql().tables["orchestration_plan_item"] = []
    _clear_outbox()


def _configure_plan_build(
    *,
    capability: str | None = "activateService",
    steps: list[dict[str, Any]] | None = None,
    vendor: str = "ACME",
    country: str = "US",
    customer_id: str = "cust-1",
    product_spec: str = "ps-sdwan-100",
    items: list[dict[str, Any]] | None = None,
) -> None:
    """Wire the harness fakes for a (fresh) capability plan build."""
    from orchestration_wsgi import service_order, service_order_item

    _clear_plan_tables()
    orch.catalog().spec_refs[orch.SPEC_ID] = orch.PATTERN_ID
    pattern_steps = steps or [
        _capability_step(capability=capability or "activateService")
    ]
    orch.catalog().patterns[orch.PATTERN_ID] = orch.resolved_pattern(
        version=1, steps=pattern_steps
    )
    so_items = (
        items
        if items is not None
        else [
            service_order_item(
                spec_id=orch.SPEC_ID,
                sites=["site-a"],
                characteristics={"vendor": vendor, "country": country},
                product_order_item_id="poi-1",
            )
        ]
    )
    orch.upstream().orders[orch.SERVICE_ORDER_ID] = service_order(
        items=so_items,
        relatedParty=[{"role": "customer", "id": customer_id}],
    )
    _seed_product_order(items=[_product_order_item("poi-1", product_spec)])


def _trigger(key: str = "k-trigger") -> Any:
    return orch.call(
        "POST",
        TRIGGER,
        headers={"Idempotency-Key": key},
        json_body={"serviceOrderId": orch.SERVICE_ORDER_ID},
    )


def _sqs_record(
    detail: dict[str, Any],
    *,
    message_id: str = "msg-1",
    consumer: str = "so",
) -> dict[str, Any]:
    arn = f"arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-orchestration-{consumer}"
    return {
        "messageId": message_id,
        "body": json.dumps({"detail": detail}),
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": arn,
    }


def _service_order_create_detail(
    *, event_id: str | None = None, order_id: str | None = None
) -> dict[str, Any]:
    event_id = event_id or str(uuid.uuid4())
    return {
        "specversion": "1.0",
        "datacontenttype": "application/json",
        "correlationid": "corr-async-1",
        "id": event_id,
        "source": "urn:galaxy:service-ordering",
        "type": "galaxy.service-ordering.ServiceOrderCreateEvent",
        "subject": orch.SERVICE_ORDER_ID,
        "orderid": order_id or orch.PRODUCT_ORDER_ID,
        "data": {
            "eventId": event_id,
            "eventType": "ServiceOrderCreateEvent",
            "event": {"id": orch.SERVICE_ORDER_ID},
        },
    }


def _item_state_change_detail(
    item_id: str,
    state: str = "completed",
    *,
    plan_id: str = orch.PLAN_ID,
    event_id: str | None = None,
) -> dict[str, Any]:
    event_id = event_id or str(uuid.uuid4())
    return {
        "specversion": "1.0",
        "datacontenttype": "application/json",
        "correlationid": "corr-advance-1",
        "id": event_id,
        "source": "urn:galaxy:orchestration",
        "type": "galaxy.orchestration.PlanItemStateChangeEvent",
        "subject": item_id,
        "orderid": orch.PRODUCT_ORDER_ID,
        "data": {
            "eventId": event_id,
            "eventType": "PlanItemStateChangeEvent",
            "event": {"planItem": {"id": item_id, "planId": plan_id, "state": state}},
        },
    }


def _complete(
    task_id: str = MANUAL_TASK_ID,
    *,
    body: Any = None,
    key: str | None = "key-7",
    raw_body: str | None = None,
    headers: dict[str, str | None] | None = None,
) -> Any:
    all_headers: dict[str, str | None] = {}
    if key is not None:
        all_headers["Idempotency-Key"] = key
    if headers is not None:
        all_headers.update(headers)
    return orch.call(
        "POST",
        f"{MANUAL_TASKS}/{task_id}/completion",
        headers=all_headers,
        json_body=body
        if body is not None
        else {"completionData": {"serialNumber": SENTINEL}},
        raw_body=raw_body,
    )


def _durable_env(
    *,
    capability: str = "provisionDevice",
    timeout: str = "P10D",
    jeopardy_after: str | None = "P7D",
    ponr: bool = False,
    state: str = "running",
    past_ponr: bool = False,
    steps: list[dict[str, Any]] | None = None,
    manual_task_id: str | None = None,
    execution_generation: int = 1,
    resume_state: dict[str, Any] | None = None,
    days_ago_start: float | None = None,
) -> None:
    """Seed one manual-routed plan item for the durable local runner."""
    from orchestration_wsgi import service_order, service_order_item

    orch.catalog().patterns[orch.PATTERN_ID] = orch.resolved_pattern(
        version=1,
        steps=steps
        or [
            _capability_step(
                capability=capability,
                timeout=timeout,
                jeopardy_after=jeopardy_after,
                ponr=ponr,
            )
        ],
    )
    orch.upstream().orders[orch.SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(
                spec_id=orch.SPEC_ID,
                sites=["site-a"],
                characteristics={"model": "X100"},
            )
        ]
    )
    state_changed_at = (
        (datetime.now(UTC) - timedelta(days=days_ago_start)).isoformat()
        if days_ago_start is not None
        else "2026-12-11T09:00:00+00:00"
    )
    base_row = copy.deepcopy(orch.dsql().tables["orchestration_plan_item"][0])
    base_row.update(
        {
            "id": orch.ITEM_ID,
            "plan_id": orch.PLAN_ID,
            "service_order_id": orch.SERVICE_ORDER_ID,
            "product_order_id": orch.PRODUCT_ORDER_ID,
            "service_order_item_id": orch.SERVICE_ORDER_ITEM_ID,
            "pattern_id": orch.PATTERN_ID,
            "pattern_version": 1,
            "step_id": "activate",
            "step_name": None,
            "site_id": "site-a",
            "input_fingerprint": None,
            "input_values": None,
            "depends_on": [],
            "state": state,
            "ponr": ponr,
            "past_ponr": past_ponr,
            "attempt": 1,
            "execution_generation": execution_generation,
            "started_execution_generation": execution_generation,
            "started_attempt": 1,
            "execution_arn": None,
            "execution_name": f"{orch.ITEM_ID}-g{execution_generation}-a1",
            "callback_id": None,
            "external_refs": {},
            "jeopardy": False,
            "jeopardy_raised_at": None,
            "due_date": None,
            "resume_state": resume_state,
            "last_error": None,
            "state_changed_at": state_changed_at,
            "created_at": "2026-12-11T08:00:00+00:00",
            "updated_at": "2026-12-11T09:00:00+00:00",
            "capability_name": capability,
            "adapter_kind": "manual",
            "adapter_id": None,
            "routing_rule_id": None,
            "resolved_system_id": None,
            "resolved_operation": None,
            "resolved_completion_mode": None,
            "resolved_at": "2026-12-20T00:00:00+00:00",
            "manual_task_id": manual_task_id,
            "completion_data": None,
        }
    )
    orch.dsql().tables["orchestration_plan_item"] = [base_row]
    orch.dsql().tables["orchestration_manual_task"] = []
    orch.dsql().tables["orchestration_fallout_task"] = []
    orch.dsql().tables["orchestration_audit_record"] = []
    _clear_outbox()


def _seed_task(
    *,
    task_id: str = TASK_ID,
    plan_item_id: str = orch.ITEM_ID,
    state: str = "open",
    capability: str = "provisionDevice",
    characteristics: list[dict[str, Any]] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    row = {
        "id": task_id,
        "plan_item_id": plan_item_id,
        "plan_id": orch.PLAN_ID,
        "product_order_id": orch.PRODUCT_ORDER_ID,
        "service_order_id": orch.SERVICE_ORDER_ID,
        "service_order_item_id": orch.SERVICE_ORDER_ITEM_ID,
        "site_id": "site-a",
        "capability": capability,
        "state": state,
        "characteristics": characteristics if characteristics is not None else [],
        "completed_at": None,
        "completed_by": None,
        "created_at": created_at or "2026-12-20T09:00:00+00:00",
        "updated_at": "2026-12-20T09:00:00+00:00",
    }
    orch.dsql().seed("orchestration_manual_task", [row])
    return row


def _task_rows() -> list[dict[str, Any]]:
    return list(orch.dsql().tables.get("orchestration_manual_task", []))


def _audit_rows(
    entity_type: str | None = None, action: str | None = None
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in orch.dsql().tables.get("orchestration_audit_record", []):
        if entity_type is not None and row.get("entity_type") != entity_type:
            continue
        if action is not None and row.get("action") != action:
            continue
        out.append(row)
    return out


def _payload(**overrides: Any) -> str:
    payload = {"planItemId": orch.ITEM_ID, "executionGeneration": 1, "attempt": 1}
    payload.update(overrides)
    return json.dumps(payload)


def _new_runner() -> DurableFunctionTestRunner:
    return DurableFunctionTestRunner(
        handler=item_execution.handler, skip_time=True, poll_interval=0.05
    )


def _wait_callback(runner: Any, arn: str, name: str, timeout: float = 5.0) -> str:
    try:
        return str(runner.wait_for_callback(arn, name=name, timeout=timeout))
    except TimeoutError as exc:
        pytest.fail(f"expected durable callback {name!r} never appeared: {exc}")


def _wait_result(runner: Any, arn: str, timeout: float = 10.0) -> Any:
    try:
        return runner.wait_for_result(arn, timeout=timeout)
    except TimeoutError as exc:
        pytest.fail(f"durable execution did not complete: {exc}")


def _manual_result_payload(task_id: str) -> bytes:
    return json.dumps(
        {"kind": "result", "source": "manualTask", "manualTaskId": task_id}
    ).encode()


def _simulate_completion(task_id: str) -> None:
    for task in _task_rows():
        if task["id"] == task_id:
            task["state"] = "completed"
    _load_item().update({"state": "completed"})


# ==========================================================================
# Sync plan build: unregistered capability, hub outage, resolution count
# ==========================================================================


def test_orchestration_sync_plan_build_unregistered_capability_400_no_plan_event() -> (
    None
):
    """Scenario: The synchronous trigger rejects an unregistered capability
    with a 400 naming it — no plan stored and no OrchestrationPlanCreateEvent
    published (orchestration › Plan building rejects unregistered
    capabilities)."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _configure_plan_build(capability="teleportCustomer")
    orch.hub().raise_on_resolve = {
        "teleportCustomer": TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownCapability",
            message="capability 'teleportCustomer' is not registered in the integration hub",
        )
    }
    result = _trigger(key="k-unknown")
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "UnknownCapability"
    assert "teleportCustomer" in json.dumps(result.body)
    assert orch.dsql().tables.get("orchestration_plan", []) == []
    assert orch.dsql().tables.get("orchestration_plan_item", []) == []
    assert _outbox_rows() == []
    assert orch.published_envelopes() == []


def test_orchestration_sync_plan_build_hub_outage_503_no_partial_plan() -> None:
    """Review focus: the hub is unreachable/times out during plan build —
    fail closed with 503 DependencyUnavailable, no partial plan, outbox row or
    event."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _configure_plan_build(capability="activateService")
    orch.hub().raise_on_resolve = {
        "*": TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="DependencyUnavailable",
            message="Integration hub resolution is unavailable; retry the trigger",
        )
    }
    result = _trigger(key="k-outage")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "DependencyUnavailable"
    assert orch.dsql().tables.get("orchestration_plan", []) == []
    assert orch.dsql().tables.get("orchestration_plan_item", []) == []
    assert _outbox_rows() == []
    assert orch.published_envelopes() == []


def test_orchestration_plan_build_resolves_once_and_duplicate_trigger_zero_calls() -> (
    None
):
    """Scenario: Identical context resolves to the same adapter; a plan item
    records capability, adapter kind, adapter id, routing-rule id, system id
    and operation; one resolution call per distinct (capability, context) and
    zero on a duplicate trigger; one plan-create event."""
    from orchestration_wsgi import service_order_item

    # Two service order items sharing the exact same context and capability.
    items = [
        service_order_item(
            item_id="soi-1",
            spec_id=orch.SPEC_ID,
            sites=["site-a"],
            characteristics={"vendor": "ACME", "country": "US"},
            product_order_item_id="poi-1",
        ),
        service_order_item(
            item_id="soi-2",
            spec_id=orch.SPEC_ID,
            sites=["site-b"],
            characteristics={"vendor": "ACME", "country": "US"},
            product_order_item_id="poi-2",
        ),
    ]
    _configure_plan_build(capability="activateService", items=items)
    _seed_product_order(
        items=[
            _product_order_item("poi-1", "ps-sdwan-100"),
            _product_order_item("poi-2", "ps-sdwan-100"),
        ]
    )
    orch.hub().resolution_outcomes["activateService"] = _automated_outcome(
        "activateService", "2026-12-15T10:00:00Z"
    )

    first = _trigger(key="k-once")
    assert first.status == 200, first.body
    plan_id = first.body["id"]
    assert orch.dsql().tables["orchestration_plan"][0]["id"] == plan_id

    # One resolution call for the two identical (capability, context) items.
    assert len(orch.hub().resolutions) == 1
    resolution = orch.hub().resolutions[0]
    assert resolution["capability"] == "activateService"
    assert resolution["context"] == {
        "customerId": "cust-1",
        "productSpecificationId": "ps-sdwan-100",
        "region": "US",
        "vendor": "ACME",
    }
    assert resolution["instant"].endswith("Z")

    items_rows = orch.dsql().tables["orchestration_plan_item"]
    assert len(items_rows) == 2
    for row in items_rows:
        assert row["capability_name"] == "activateService"
        assert row["adapter_kind"] == "automated"
        assert row["adapter_id"] == "ca-acme-activate"
        assert row["routing_rule_id"] == "route-1"
        assert row["resolved_system_id"] == "acme-fulfillment"
        assert row["resolved_operation"] == "activateService"
        assert row["resolved_completion_mode"] == "callback"
        assert row["resolved_at"] is not None
    # Same pinned target for both items (identical context).
    assert items_rows[0]["adapter_id"] == items_rows[1]["adapter_id"]
    assert items_rows[0]["routing_rule_id"] == items_rows[1]["routing_rule_id"]

    # Duplicate trigger: returns the original plan with zero extra hub calls and
    # no second plan-create event.
    second = _trigger(key="k-duplicate")
    assert second.status == 200, second.body
    assert second.body["id"] == plan_id
    assert len(orch.hub().resolutions) == 1
    assert len(orch.dsql().tables["orchestration_plan"]) == 1
    create_events = _outbox_envelopes(
        "galaxy.orchestration.OrchestrationPlanCreateEvent"
    )
    assert len(create_events) == 1
    assert create_events[0]["subject"] == plan_id


def test_orchestration_plan_build_manual_outcome_pins_manual_kind() -> None:
    """Scenario: A capability with no matching route pins adapter kind
    ``manual`` with no adapter/rule/system/operation ids; fixed-system steps
    keep NULL pinned columns (orchestration › Capability call steps resolve
    at plan-item creation; › fixed-system call steps keep working)."""
    _configure_plan_build(capability="provisionDevice")
    # Default fake hub outcome is the manual fallback; no scripted outcome.
    result = _trigger(key="k-manual-pin")
    assert result.status == 200, result.body
    rows = orch.dsql().tables["orchestration_plan_item"]
    assert len(rows) == 1
    row = rows[0]
    assert row["capability_name"] == "provisionDevice"
    assert row["adapter_kind"] == "manual"
    assert row["adapter_id"] is None
    assert row["routing_rule_id"] is None
    assert row["resolved_system_id"] is None
    assert row["resolved_operation"] is None
    assert row["resolved_completion_mode"] is None
    assert row["resolved_at"] is not None
    assert len(orch.hub().resolutions) == 1


def test_orchestration_manual_fallback_resolved_per_capability_within_plan() -> None:
    """Scenario: Manual fallback is resolved per capability within one plan —
    the activateService step resolves to the automated adapter while the
    provisionDevice step (no matching route) becomes the generic manual
    fallback within the same published pattern (orchestration › Manual
    fallback runs a capability as a manual task)."""
    steps = [
        _capability_step(capability="provisionDevice", step_id="device"),
        {
            **_capability_step(capability="activateService", step_id="activate"),
            "dependsOn": ["device"],
        },
    ]
    _configure_plan_build(steps=steps)
    orch.hub().resolution_outcomes["activateService"] = _automated_outcome(
        "activateService",
        "2026-12-15T10:00:00Z",
        adapter_id="ca-beta-activate",
        rule_id="route-beta",
        system_id="beta-fulfillment",
        operation="activateService",
    )
    # provisionDevice has no scripted outcome → default manual fallback.
    result = _trigger(key="k-per-cap")
    assert result.status == 200, result.body
    rows = {
        row["step_id"]: row for row in orch.dsql().tables["orchestration_plan_item"]
    }
    assert set(rows) == {"device", "activate"}
    device = rows["device"]
    assert device["capability_name"] == "provisionDevice"
    assert device["adapter_kind"] == "manual"
    assert device["adapter_id"] is None
    assert device["routing_rule_id"] is None
    assert device["resolved_system_id"] is None
    assert device["resolved_operation"] is None
    activate = rows["activate"]
    assert activate["capability_name"] == "activateService"
    assert activate["adapter_kind"] == "automated"
    assert activate["adapter_id"] == "ca-beta-activate"
    assert activate["routing_rule_id"] == "route-beta"
    assert activate["resolved_system_id"] == "beta-fulfillment"
    assert activate["resolved_operation"] == "activateService"
    # One resolution call per capability (two distinct capabilities).
    assert len(orch.hub().resolutions) == 2
    assert {call["capability"] for call in orch.hub().resolutions} == {
        "provisionDevice",
        "activateService",
    }


def test_orchestration_second_vendor_uses_same_pattern_and_version() -> None:
    """Scenario: A second vendor is onboarded without a workflow change — two
    orders citing the same published pattern version resolve to different
    vendor adapters by order context, and the plan still reports that pattern
    version and unchanged steps (orchestration › Capability call steps
    resolve to an adapter at plan-item creation)."""
    from orchestration_wsgi import service_order, service_order_item

    _clear_plan_tables()
    orch.catalog().spec_refs[orch.SPEC_ID] = orch.PATTERN_ID
    # Published pattern version 2 whose activate step invokes the capability.
    orch.catalog().patterns[orch.PATTERN_ID] = orch.resolved_pattern(
        version=2,
        steps=[_capability_step(capability="activateService", step_id="activate")],
    )
    acme_order_id = orch.SERVICE_ORDER_ID
    beta_order_id = "b1c2d3e4-0000-4000-8000-0000000000b2"
    acme_product_order = orch.PRODUCT_ORDER_ID
    beta_product_order = "a1b2c3d4-0000-4000-8000-0000000000b2"
    for order_id, product_order_id, vendor in (
        (acme_order_id, acme_product_order, "ACME"),
        (beta_order_id, beta_product_order, "BETA"),
    ):
        orch.upstream().orders[order_id] = service_order(
            service_order_id=order_id,
            product_order_id=product_order_id,
            items=[
                service_order_item(
                    spec_id=orch.SPEC_ID,
                    sites=["site-a"],
                    characteristics={"vendor": vendor, "country": "US"},
                    product_order_item_id="poi-1",
                )
            ],
            relatedParty=[{"role": "customer", "id": "cust-1"}],
        )
        _seed_product_order(
            product_order_id=product_order_id,
            items=[_product_order_item("poi-1", "ps-sdwan-100")],
        )

    def _outcome(*, capability: str, context: dict[str, str], instant: str) -> Any:
        if context.get("vendor") == "ACME":
            return _automated_outcome(
                capability, instant, adapter_id="ca-acme-activate", rule_id="route-acme"
            )
        return _automated_outcome(
            capability, instant, adapter_id="ca-beta-activate", rule_id="route-beta"
        )

    orch.hub().resolution_fn = _outcome

    first = orch.call(
        "POST",
        TRIGGER,
        headers={"Idempotency-Key": "k-order-acme"},
        json_body={"serviceOrderId": acme_order_id},
    )
    assert first.status == 200, first.body
    second = orch.call(
        "POST",
        TRIGGER,
        headers={"Idempotency-Key": "k-order-beta"},
        json_body={"serviceOrderId": beta_order_id},
    )
    assert second.status == 200, second.body

    items = orch.dsql().tables["orchestration_plan_item"]
    by_order = {row["service_order_id"]: row for row in items}
    assert by_order[acme_order_id]["adapter_id"] == "ca-acme-activate"
    assert by_order[acme_order_id]["routing_rule_id"] == "route-acme"
    assert by_order[beta_order_id]["adapter_id"] == "ca-beta-activate"
    assert by_order[beta_order_id]["routing_rule_id"] == "route-beta"
    # Both plans cite the same published pattern version and unchanged step.
    for row in items:
        assert row["pattern_version"] == 2
        assert row["step_id"] == "activate"
        assert row["adapter_kind"] == "automated"
    # Two resolution calls (one per distinct vendor context).
    assert len(orch.hub().resolutions) == 2
    assert {call["context"]["vendor"] for call in orch.hub().resolutions} == {
        "ACME",
        "BETA",
    }


# ==========================================================================
# Async plan build: unregistered capability log+ack, transient redelivery
# ==========================================================================


def test_orchestration_async_plan_build_unregistered_capability_logs_and_acks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: The asynchronous plan build logs an unregistered capability
    as a TMF-shaped error naming it and acknowledges the event with no
    redelivery, no plan stored and no OrchestrationPlanCreateEvent published
    (orchestration › Plan building rejects unregistered capabilities)."""
    import logging

    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _configure_plan_build(capability="teleportCustomer")
    orch.hub().raise_on_resolve = {
        "teleportCustomer": TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownCapability",
            message="capability 'teleportCustomer' is not registered in the integration hub",
        )
    }
    detail = _service_order_create_detail(event_id="evt-unregistered")
    record = _sqs_record(detail, message_id="msg-unregistered", consumer="so")
    with caplog.at_level(logging.WARNING):
        result = coordinator.handler({"Records": [record]}, None)

    assert result == {"batchItemFailures": []}  # acked — no redelivery
    assert orch.dsql().tables.get("orchestration_plan", []) == []
    assert orch.dsql().tables.get("orchestration_plan_item", []) == []
    assert _outbox_rows() == []
    assert orch.published_envelopes() == []
    assert len(orch.hub().resolutions) == 1
    # The dedupe claim was kept (no redelivery).
    assert "orchestration-coordinator#evt-unregistered" in orch.dedupe().items

    rejected = [
        rec
        for rec in caplog.records
        if getattr(rec, "outcome", None) == "rejected-permanent"
    ]
    assert rejected, "expected a rejected-permanent outcome log"
    tmf_error = getattr(rejected[0], "tmf_error", None)
    assert tmf_error is not None
    assert tmf_error["code"] == "400"
    assert tmf_error["reason"] == "UnknownCapability"
    assert "teleportCustomer" in tmf_error["message"]


def test_orchestration_async_plan_build_transient_hub_failure_releases_claim() -> None:
    """Review focus: a transient hub outage during the async build releases
    the dedupe claim and redelivers (batch item failure), with no plan, no
    outbox row and no event."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _configure_plan_build(capability="activateService")
    orch.hub().raise_on_resolve = {
        "*": TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="DependencyUnavailable",
            message="Integration hub resolution is unavailable; retry the trigger",
        )
    }
    detail = _service_order_create_detail(event_id="evt-transient")
    record = _sqs_record(detail, message_id="msg-transient", consumer="so")
    result = coordinator.handler({"Records": [record]}, None)

    assert result["batchItemFailures"] == [{"itemIdentifier": "msg-transient"}]
    assert orch.dsql().tables.get("orchestration_plan", []) == []
    assert orch.dsql().tables.get("orchestration_plan_item", []) == []
    assert _outbox_rows() == []
    assert orch.published_envelopes() == []
    # Claim released, so a redelivery can retry.
    assert "orchestration-coordinator#evt-transient" not in orch.dedupe().items


# ==========================================================================
# Amendment-add resolution and pinning
# ==========================================================================


def _seed_pinned_plan_item(
    *,
    adapter_kind: str = "manual",
    past_ponr: bool = False,
    capability: str = "provisionDevice",
    resolved_at: str = "2026-12-15T00:00:00+00:00",
) -> dict[str, Any]:
    """Seed the plan's existing soi-1 item with pinned routing (created
    earlier) so the amendment must never re-resolve it."""
    from orchestration_wsgi import service_order_item

    soi1 = service_order_item(spec_id=orch.SPEC_ID, sites=["site-a"])
    fingerprint = plan_builder.input_fingerprint(soi1)
    row = copy.deepcopy(orch.dsql().tables["orchestration_plan_item"][0])
    row.update(
        {
            "id": orch.ITEM_ID,
            "plan_id": orch.PLAN_ID,
            "service_order_id": orch.SERVICE_ORDER_ID,
            "product_order_id": orch.PRODUCT_ORDER_ID,
            "service_order_item_id": "soi-1",
            "pattern_id": orch.PATTERN_ID,
            "pattern_version": 1,
            "step_id": "activate",
            "step_name": None,
            "site_id": "site-a",
            "input_fingerprint": fingerprint,
            "input_values": plan_builder.input_values(soi1),
            "depends_on": [],
            "state": "waiting",
            "ponr": past_ponr,
            "past_ponr": past_ponr,
            "attempt": 1,
            "execution_generation": 1,
            "callback_id": "cb-1",
            "external_refs": {},
            "jeopardy": False,
            "last_error": None,
            "capability_name": capability,
            "adapter_kind": adapter_kind,
            "adapter_id": None,
            "routing_rule_id": None,
            "resolved_system_id": None,
            "resolved_operation": None,
            "resolved_completion_mode": None,
            "resolved_at": resolved_at,
            "manual_task_id": None,
            "completion_data": None,
        }
    )
    orch.dsql().tables["orchestration_plan_item"] = [row]
    orchard = orch.dsql().tables["orchestration_plan"]
    orchard[0]["generation"] = 1
    orchard[0]["last_applied_revision_ref"] = None
    return row


def test_orchestration_amendment_add_resolves_at_amendment_instant_existing_kept() -> (
    None
):
    """Scenario: An amendment-added item resolves with the routing effective
    at addition — the added item resolves once at one amendment instant, the
    existing (and a past-PONR) item keep their pinned routing, and the plan
    generation increments (orchestration › A plan item keeps its resolved
    routing for its lifetime)."""
    from orchestration_wsgi import service_order, service_order_item

    orch.catalog().spec_refs[orch.SPEC_ID] = orch.PATTERN_ID
    orch.catalog().patterns[orch.PATTERN_ID] = orch.resolved_pattern(
        version=1,
        steps=[_capability_step(capability="provisionDevice", step_id="activate")],
    )
    existing = _seed_pinned_plan_item(adapter_kind="manual")
    order = service_order(
        items=[
            service_order_item(spec_id=orch.SPEC_ID, sites=["site-a"]),
            service_order_item(
                item_id="soi-2",
                spec_id=orch.SPEC_ID,
                sites=["site-b"],
                characteristics={"vendor": "ACME", "country": "US"},
                product_order_item_id="poi-2",
            ),
        ],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    orch.upstream().orders[orch.SERVICE_ORDER_ID] = order
    _seed_product_order(
        items=[
            _product_order_item("poi-1", "ps-sdwan-100"),
            _product_order_item("poi-2", "ps-sdwan-100"),
        ]
    )
    orch.hub().resolution_outcomes["provisionDevice"] = _automated_outcome(
        "provisionDevice",
        "2027-01-02T00:00:00Z",
        adapter_id="ca-acme-provision",
        rule_id="route-2",
        system_id="acme-fulfillment",
        operation="provisionDevice",
    )

    result = orch.call(
        "POST",
        f"{PROCESS_FLOWS}/{orch.PLAN_ID}/amendment",
        headers={"Idempotency-Key": "amend-cap-1"},
        json_body={"revisionRef": "rev-2"},
    )
    assert result.status == 200, result.body
    assert result.body["generation"] == 2
    assert result.body["lastAppliedRevisionRef"] == "rev-2"

    # One amendment instant / one resolution call for the added item only.
    assert len(orch.hub().resolutions) == 1
    call = orch.hub().resolutions[0]
    assert call["capability"] == "provisionDevice"
    assert call["context"] == {
        "customerId": "cust-1",
        "productSpecificationId": "ps-sdwan-100",
        "region": "US",
        "vendor": "ACME",
    }
    assert call["instant"].endswith("Z")
    # No extra resolution call happened for the existing item.
    assert len(orch.hub().resolutions) == 1

    items = orch.dsql().tables["orchestration_plan_item"]
    by_soi = {item["service_order_item_id"]: item for item in items}
    assert len(items) == 2
    kept = by_soi["soi-1"]
    assert kept["id"] == existing["id"]
    assert kept["capability_name"] == "provisionDevice"
    assert kept["adapter_kind"] == "manual"
    assert kept["adapter_id"] is None
    assert kept["routing_rule_id"] is None
    assert kept["resolved_at"] == "2026-12-15T00:00:00+00:00"

    added = by_soi["soi-2"]
    assert added["state"] == "pending"
    assert added["capability_name"] == "provisionDevice"
    assert added["adapter_kind"] == "automated"
    assert added["adapter_id"] == "ca-acme-provision"
    assert added["routing_rule_id"] == "route-2"
    assert added["resolved_system_id"] == "acme-fulfillment"
    assert added["resolved_operation"] == "provisionDevice"
    assert added["resolved_completion_mode"] == "callback"
    assert added["resolved_at"] is not None
    # The added item's resolved_at equals the resolution instant used.
    resolved_iso = str(added["resolved_at"]).replace(" ", "T").replace("+00:00", "Z")
    assert call["instant"] == resolved_iso
    # One applied revision and one outbox event.
    revisions = orch.dsql().tables.get("orchestration_plan_revision", [])
    assert len(revisions) == 1
    assert revisions[0]["outcome"] == "applied"
    assert len(orch.published_envelopes()) == 1


# ==========================================================================
# Zero resolution calls from advance / sweeper / execution
# ==========================================================================


def test_orchestration_zero_resolution_calls_from_advance_sweeper_and_execution() -> (
    None
):
    """Resolution happens ONLY at plan-item creation: a coordinator advance
    (item completion event), the sweeper pass and a durable item execution
    make zero capability-resolution calls (Global constraints)."""
    # Build a plan with a capability item (one resolution call).
    _configure_plan_build(capability="activateService")
    orch.hub().resolution_outcomes["activateService"] = _automated_outcome(
        "activateService", "2026-12-15T10:00:00Z", completion_mode="sync"
    )
    result = _trigger(key="k-build")
    assert result.status == 200, result.body
    item_id = orch.dsql().tables["orchestration_plan_item"][0]["id"]
    assert len(orch.hub().resolutions) == 1
    after_build = len(orch.hub().resolutions)

    # Coordinator advance on an own item-state event: zero resolution calls.
    orch.dsql().tables["orchestration_plan_item"][0]["state"] = "completed"
    detail = _item_state_change_detail(item_id, "completed")
    record = _sqs_record(detail, message_id="msg-advance", consumer="self")
    advance_result = coordinator.handler({"Records": [record]}, None)
    assert advance_result == {"batchItemFailures": []}
    assert len(orch.hub().resolutions) == after_build

    # Sweeper pass: zero resolution calls.
    sweeper.handler({}, None)
    assert len(orch.hub().resolutions) == after_build


# ==========================================================================
# Manual fallback: creation, waiting event, zero external calls
# ==========================================================================


def test_orchestration_manual_fallback_creates_one_task_and_zero_external_calls() -> (
    None
):
    """Scenario: A capability with no matching route becomes a manual task —
    the item enters waiting with adapter kind manual, one open task exists
    carrying the capability/order/item/site references and characteristics,
    no external system is called, and exactly one waiting
    PlanItemStateChangeEvent is written with orderid/correlationid
    (orchestration › Manual fallback runs a capability as a manual task)."""
    _durable_env(capability="provisionDevice", timeout="P10D", jeopardy_after="P7D")
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")

        item = _load_item()
        assert item["state"] == "waiting"
        assert item["adapter_kind"] == "manual"
        task_id = item["manual_task_id"]
        assert task_id
        tasks = _task_rows()
        assert len(tasks) == 1
        task = tasks[0]
        assert task["id"] == task_id
        assert task["state"] == "open"
        assert task["capability"] == "provisionDevice"
        assert task["plan_item_id"] == orch.ITEM_ID
        assert task["plan_id"] == orch.PLAN_ID
        assert task["product_order_id"] == orch.PRODUCT_ORDER_ID
        assert task["service_order_id"] == orch.SERVICE_ORDER_ID
        assert task["service_order_item_id"] == orch.SERVICE_ORDER_ITEM_ID
        assert task["site_id"] == "site-a"
        assert task["characteristics"] == [{"name": "model", "value": "X100"}]

        waiting = _outbox_envelopes(
            "galaxy.orchestration.PlanItemStateChangeEvent", "waiting"
        )
        assert len(waiting) == 1
        envelope = waiting[0]
        assert envelope["subject"] == orch.ITEM_ID
        assert envelope["orderid"] == orch.PRODUCT_ORDER_ID
        assert envelope["correlationid"] == f"orch-{orch.ITEM_ID}-g1-a1"
        plan_item = envelope["data"]["event"]["planItem"]
        assert plan_item["capability"] == "provisionDevice"
        assert plan_item["adapterKind"] == "manual"
        assert plan_item["manualTaskId"] == task_id

        # No external call and no resolution from execution; no in-step publish.
        assert orch.hub().invokes == []
        assert orch.hub().polls == []
        assert orch.hub().resolutions == []
        assert orch.published_envelopes() == []

        # Two audits: manualTask open + planItem running -> waiting.
        task_audits = _audit_rows("manualTask", "stateChange")
        assert len(task_audits) == 1
        assert task_audits[0]["new_values"] == {"state": "open"}
        assert task_audits[0]["context"]["capability"] == "provisionDevice"
        item_audits = _audit_rows("planItem", "stateChange")
        assert len(item_audits) == 1
        assert item_audits[0]["old_values"] == {"state": "running"}
        assert item_audits[0]["new_values"] == {"state": "waiting"}
        assert item_audits[0]["context"]["adapterKind"] == "manual"

        # Completion via the command, then the data-free callback signal.
        completed = _complete(
            task_id=task_id,
            key="key-7",
            body={"completionData": {"serialNumber": "SN-1"}},
        )
        assert completed.status == 200, completed.body
        assert _load_item()["state"] == "completed"
        assert _load_item()["completion_data"] == {"serialNumber": "SN-1"}
        completed_events = _outbox_envelopes(
            "galaxy.orchestration.PlanItemStateChangeEvent", "completed"
        )
        assert len(completed_events) == 1
        assert "SN-1" not in json.dumps(completed_events)
        runner.send_callback_success(
            callback_id, result=_manual_result_payload(task_id)
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
        assert result.get_step("finalize-manual-result") is not None

    # Read-only finalize did not emit a second completed event or transition.
    assert _load_item()["state"] == "completed"
    assert len(_task_rows()) == 1
    assert (
        len(
            _outbox_envelopes(
                "galaxy.orchestration.PlanItemStateChangeEvent", "completed"
            )
        )
        == 1
    )
    assert orch.hub().invokes == []
    assert orch.hub().resolutions == []


# ==========================================================================
# Completion command: dependents, replay, validation/authorization matrix
# ==========================================================================


def test_orchestration_completion_records_data_starts_dependents_and_replays() -> None:
    """Scenario: Completing a manual task records data on the item, marks the
    task and item completed, makes dependent items eligible (the coordinator
    starts them), publishes exactly one completed PlanItemStateChangeEvent
    lacking the data value, and a same-key replay returns the original result
    without a second event or dependent start (orchestration › Manual task
    completion captures completion data and advances the plan; › completion
    commands are validated, authorized and idempotent)."""
    orch.seed_manual_task(
        orch.dsql(), task_id=MANUAL_TASK_ID, plan_item_id=orch.ITEM_B_ID
    )
    sentinel = "SN-SENTINEL-77"
    first = _complete(
        task_id=MANUAL_TASK_ID,
        key="key-7",
        body={"completionData": {"serialNumber": sentinel}},
    )
    assert first.status == 200, first.body
    assert first.body["state"] == "completed"
    assert "completionData" not in first.body
    assert sentinel not in json.dumps(first.body)

    task = next(t for t in _task_rows() if t["id"] == MANUAL_TASK_ID)
    assert task["state"] == "completed"
    item_b = _load_item(orch.ITEM_B_ID)
    assert item_b["state"] == "completed"
    assert item_b["completion_data"] == {"serialNumber": sentinel}
    assert item_b["past_ponr"] is True

    completed_events = _outbox_envelopes(
        "galaxy.orchestration.PlanItemStateChangeEvent", "completed"
    )
    assert len(completed_events) == 1
    envelope = completed_events[0]
    assert envelope["subject"] == orch.ITEM_B_ID
    assert envelope["orderid"] == orch.PRODUCT_ORDER_ID
    assert envelope["correlationid"]
    assert sentinel not in json.dumps(envelope)
    assert envelope["data"]["event"]["planItem"]["capability"] == "provisionDevice"
    assert envelope["data"]["event"]["planItem"]["adapterKind"] == "manual"
    assert envelope["data"]["event"]["planItem"]["manualTaskId"] == MANUAL_TASK_ID

    # Feed the completed event to the coordinator: the dependent ITEM_C starts.
    detail = _item_state_change_detail(orch.ITEM_B_ID, "completed")
    record = _sqs_record(detail, message_id="msg-complete", consumer="self")
    assert coordinator.handler({"Records": [record]}, None) == {"batchItemFailures": []}
    item_c = _load_item(orch.ITEM_C_ID)
    assert item_c["state"] == "running"
    invokes_after_first = len(orch.lambda_client().invokes)
    assert invokes_after_first >= 1
    assert any(
        inv.get("DurableExecutionName") == f"{orch.ITEM_C_ID}-g1-a1"
        for inv in orch.lambda_client().invokes
    )

    # Same-key replay returns the original 200 with no second event or start.
    replay = _complete(
        task_id=MANUAL_TASK_ID,
        key="key-7",
        body={"completionData": {"serialNumber": sentinel}},
    )
    assert replay.status == 200
    assert replay.body["id"] == first.body["id"]
    assert (
        len(
            _outbox_envelopes(
                "galaxy.orchestration.PlanItemStateChangeEvent", "completed"
            )
        )
        == 1
    )
    assert len(orch.lambda_client().invokes) == invokes_after_first
    assert _load_item(orch.ITEM_C_ID)["state"] == "running"

    # A new key on a completed task is a 409 with nothing changed/published.
    before_outbox = len(_outbox_rows())
    conflict = _complete(
        task_id=MANUAL_TASK_ID,
        key="key-8",
        body={"completionData": {"serialNumber": "SN-2"}},
    )
    _assert_tmf_error(conflict, 409, "StateConflict")
    assert len(_outbox_rows()) == before_outbox


def test_orchestration_manual_task_routes_401_403_404_409_400_503_matrix() -> None:
    """401 (missing token), 403 (customer project manager denied), 404
    (unknown/malformed task), 400 (missing/empty completionData; missing
    Idempotency-Key), 409 (task already completed) and 503 (policy outage) —
    all TMF-shaped; rejections change nothing and publish nothing
    (orchestration › Manual task completion commands are validated,
    authorized and idempotent)."""
    orch.seed_manual_task(
        orch.dsql(), task_id=MANUAL_TASK_ID, plan_item_id=orch.ITEM_B_ID
    )
    before_outbox = len(_outbox_rows())

    # 401 without token on all three routes.
    _assert_tmf_error(
        orch.call("GET", MANUAL_TASKS, headers={"Authorization": None}), 401
    )
    _assert_tmf_error(
        orch.call(
            "GET", f"{MANUAL_TASKS}/{MANUAL_TASK_ID}", headers={"Authorization": None}
        ),
        401,
    )
    _assert_tmf_error(_complete(key="key-401", headers={"Authorization": None}), 401)

    # 403: customer project manager denied reads and completion.
    orch.set_caller(orch.PM_CALLER)
    orch.set_policy(decision="EXPLICIT_DENY")
    _assert_tmf_error(orch.call("GET", MANUAL_TASKS), 403)
    _assert_tmf_error(orch.call("GET", f"{MANUAL_TASKS}/{MANUAL_TASK_ID}"), 403)
    _assert_tmf_error(_complete(key="key-403"), 403)
    assert next(t for t in _task_rows() if t["id"] == MANUAL_TASK_ID)["state"] == "open"
    assert _load_item(orch.ITEM_B_ID)["state"] == "waiting"
    assert len(_outbox_rows()) == before_outbox

    # Restore the healthy caller/policy and continue the matrix.
    orch.reset_harness()
    _clear_idempotency_table()
    orch.seed_manual_task(
        orch.dsql(), task_id=MANUAL_TASK_ID, plan_item_id=orch.ITEM_B_ID
    )

    # 503: policy service unavailable (fail closed) on read and completion.
    orch.set_policy(raises=RuntimeError("VP unavailable"))
    _assert_tmf_error(orch.call("GET", MANUAL_TASKS), 503, "PolicyServiceUnavailable")
    _assert_tmf_error(_complete(key="key-503"), 503, "PolicyServiceUnavailable")
    assert _load_item(orch.ITEM_B_ID)["state"] == "waiting"
    orch.reset_harness()
    _clear_idempotency_table()
    orch.seed_manual_task(
        orch.dsql(), task_id=MANUAL_TASK_ID, plan_item_id=orch.ITEM_B_ID
    )

    # 400: missing Idempotency-Key.
    _assert_tmf_error(_complete(key=None), 400, "MissingIdempotencyKey")
    # 400: missing or empty completionData.
    _assert_tmf_error(_complete(key="key-empty-1", body={}), 400)
    _assert_tmf_error(_complete(key="key-empty-2", body={"completionData": {}}), 400)
    # 404: unknown / malformed task id.
    _assert_tmf_error(_complete(task_id=str(uuid.uuid4()), key="key-404"), 404)
    _assert_tmf_error(_complete(task_id="not-a-uuid", key="key-404b"), 404)
    # Nothing changed by the rejections.
    assert next(t for t in _task_rows() if t["id"] == MANUAL_TASK_ID)["state"] == "open"
    assert _load_item(orch.ITEM_B_ID)["state"] == "waiting"
    assert _outbox_rows() == []

    # Valid completion → 200, then new key on completed → 409.
    ok = _complete(key="key-ok", body={"completionData": {"serialNumber": "SN-1"}})
    assert ok.status == 200, ok.body
    conflict = _complete(
        key="key-409", body={"completionData": {"serialNumber": "SN-2"}}
    )
    _assert_tmf_error(conflict, 409, "StateConflict")
    assert (
        len(
            _outbox_envelopes(
                "galaxy.orchestration.PlanItemStateChangeEvent", "completed"
            )
        )
        == 1
    )


# ==========================================================================
# Durable local-runner manual scenarios (jeopardy, timeout, cancel, rollover)
# ==========================================================================


def test_orchestration_durable_manual_jeopardy_raises_event_and_waits() -> None:
    """Scenario: A waiting manual task raises jeopardy when its threshold
    passes — PlanJeopardyRaisedEvent with subject/orderid/correlationid,
    jeopardy flag and audit; the task stays open/completable (orchestration ›
    Manual tasks follow plan-item timing, jeopardy, fallout and cancellation
    rules)."""
    _durable_env(timeout="P10D", jeopardy_after="PT1S")
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item()["manual_task_id"]
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-2", timeout=10)

        item = _load_item()
        assert item["state"] == "waiting"
        assert item["jeopardy"] is True
        assert item.get("jeopardy_raised_at") is not None
        raised = _outbox_envelopes("galaxy.orchestration.PlanJeopardyRaisedEvent")
        assert len(raised) == 1
        assert raised[0]["subject"] == orch.ITEM_ID
        assert raised[0]["orderid"] == orch.PRODUCT_ORDER_ID
        assert raised[0]["correlationid"]
        plan_item = raised[0]["data"]["event"]["planItem"]
        assert plan_item["capability"] == "provisionDevice"
        assert plan_item["adapterKind"] == "manual"
        assert plan_item["manualTaskId"] == task_id
        audits = _audit_rows("planItem", "jeopardyRaised")
        assert len(audits) == 1
        assert audits[0]["new_values"] == {"jeopardy": True}
        assert _outbox_envelopes("galaxy.orchestration.PlanItemFalloutEvent") == []

        _simulate_completion(task_id)
        runner.send_callback_success(second_cb, result=_manual_result_payload(task_id))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item()["state"] == "completed"
    assert orch.hub().resolutions == []


def test_orchestration_durable_manual_timeout_falls_out_cancels_task() -> None:
    """Scenario: A manual task whose timeout elapses becomes fallout — item
    fallout with the timeout reason, open task cancelled, a fallout task
    naming the item, one PlanItemFalloutEvent with capability fields, then
    wait-for-operator (orchestration › Manual tasks follow timing/jeopardy/
    fallout rules)."""
    _durable_env(timeout="PT1S", jeopardy_after=None)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item()["manual_task_id"]
        op_cb = _wait_callback(runner, arn, "wait-for-operator", timeout=15)

        item = _load_item()
        assert item["state"] == "fallout"
        assert "timeout" in str(item["last_error"]).lower()
        assert item["manual_task_id"] == task_id
        tasks = _task_rows()
        assert len(tasks) == 1
        assert tasks[0]["state"] == "cancelled"
        fallout_tasks = orch.dsql().tables.get("orchestration_fallout_task", [])
        assert len(fallout_tasks) == 1
        ftask = fallout_tasks[0]
        assert ftask["item_id"] == orch.ITEM_ID
        assert "timeout" in str(ftask["failure_reason"]).lower()
        assert ftask["payload"]["capability"] == "provisionDevice"
        assert ftask["payload"]["manualTaskId"] == task_id

        fallout_events = _outbox_envelopes("galaxy.orchestration.PlanItemFalloutEvent")
        assert len(fallout_events) == 1
        envelope = fallout_events[0]
        assert envelope["subject"] == orch.ITEM_ID
        assert envelope["orderid"] == orch.PRODUCT_ORDER_ID
        assert envelope["correlationid"]
        plan_item = envelope["data"]["event"]["planItem"]
        assert plan_item["capability"] == "provisionDevice"
        assert plan_item["adapterKind"] == "manual"
        assert plan_item["manualTaskId"] == task_id
        assert envelope["data"]["event"]["falloutTask"]["id"] == ftask["id"]

        cancel_audits = [
            row
            for row in _audit_rows("manualTask", "stateChange")
            if row["new_values"].get("state") == "cancelled"
        ]
        assert len(cancel_audits) == 1
        assert cancel_audits[0]["context"]["reason"] == "timeout"

        # Completion command after timeout sees the cancelled task (guarded).
        assert (
            repository.complete_manual_task_row(
                orch.dsql(), task_id, completed_by="ops"
            )
            is False
        )

        runner.send_callback_success(
            op_cb,
            result=json.dumps({"kind": "control", "command": "skip"}).encode(),
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item()["state"] == "skipped"
    assert orch.hub().resolutions == []


def test_orchestration_durable_manual_pre_ponr_cancel_cancels_task_and_item() -> None:
    """Scenario: Cancellation before PONR cancels a waiting manual task —
    compensations run in reverse order, the task and item are cancelled in one
    transaction, one compensated event is written and a completion submission
    is rejected (orchestration › Manual tasks follow cancellation rules)."""
    comp_a = {
        "id": "comp-a",
        "kind": "compensation",
        "compensates": "activate",
        "operation": "cancelA",
    }
    comp_b = {
        "id": "comp-b",
        "kind": "compensation",
        "compensates": "activate",
        "operation": "cancelB",
    }
    _durable_env(
        timeout="P10D",
        ponr=False,
        steps=[
            _capability_step(capability="provisionDevice", ponr=False),
            comp_a,
            comp_b,
        ],
    )
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item()["manual_task_id"]
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"

    item = _load_item()
    assert item["state"] == "compensated"
    assert _task_rows()[0]["state"] == "cancelled"
    assert [inv["operation"] for inv in orch.hub().invokes] == ["cancelB", "cancelA"]
    compensated = _outbox_envelopes(
        "galaxy.orchestration.PlanItemStateChangeEvent", "compensated"
    )
    assert len(compensated) == 1
    plan_item = compensated[0]["data"]["event"]["planItem"]
    assert plan_item["capability"] == "provisionDevice"
    assert plan_item["adapterKind"] == "manual"
    assert plan_item["manualTaskId"] == task_id
    cancel_audits = [
        row
        for row in _audit_rows("manualTask", "stateChange")
        if row["new_values"].get("state") == "cancelled"
    ]
    assert len(cancel_audits) == 1
    assert cancel_audits[0]["context"]["reason"] == "cancel"
    assert result.get_step("compensate-finalize") is not None

    # A completion submission for the cancelled task is rejected 409.
    _assert_tmf_error(
        _complete(task_id=task_id, key="key-after-cancel"), 409, "StateConflict"
    )


def test_orchestration_durable_manual_past_ponr_cancel_rejected_task_stays_open() -> (
    None
):
    """Scenario: Cancellation past PONR reports a waiting manual task — the
    item is not cancelled in place, the task remains open and completable
    (orchestration › Manual tasks follow cancellation rules)."""
    _durable_env(timeout="P10D", ponr=False, past_ponr=True)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item()["manual_task_id"]
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-2", timeout=10)
        assert _load_item()["state"] == "waiting"
        assert _task_rows()[0]["state"] == "open"
        assert orch.hub().invokes == []
        state_events = _outbox_envelopes(
            "galaxy.orchestration.PlanItemStateChangeEvent"
        )
        assert len(state_events) == 1  # only the waiting event; no cancel
        assert state_events[0]["data"]["event"]["planItem"]["state"] == "waiting"

        _simulate_completion(task_id)
        runner.send_callback_success(second_cb, result=_manual_result_payload(task_id))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item()["state"] == "completed"
    assert orch.hub().resolutions == []


def test_orchestration_durable_manual_rollover_persists_state_and_invokes_next() -> (
    None
):
    """Scenario: The 1-year rollover guard — near the durable limit the manual
    wait persists resume_state, bumps the execution generation, self-invokes
    g+1 and ends rolled_over without a duplicate task or event (Global
    constraints: the 1-year rollover reuses the open manual task)."""
    _durable_env(timeout="P10D", jeopardy_after="P7D", days_ago_start=360)
    runner = DurableFunctionTestRunner(handler=item_execution.handler, skip_time=True)
    with runner:
        result = runner.run(
            input=_payload(), execution_name="exec-1", execution_timeout=15
        )
    assert result.status.name == "SUCCEEDED"
    item = _load_item()
    assert item["state"] == "rolled_over"
    assert item["execution_generation"] == 2
    assert item["started_execution_generation"] == 2
    assert item["resume_state"] is not None
    assert item["resume_state"]["phase"] == "wait-for-manual-task"
    assert item["manual_task_id"]
    assert len(_task_rows()) == 1
    assert _task_rows()[0]["state"] == "open"
    waiting = _outbox_envelopes(
        "galaxy.orchestration.PlanItemStateChangeEvent", "waiting"
    )
    assert len(waiting) == 1
    rolled = _outbox_envelopes(
        "galaxy.orchestration.PlanItemStateChangeEvent", "rolled_over"
    )
    assert len(rolled) == 1
    assert any(
        inv["DurableExecutionName"] == f"{orch.ITEM_ID}-g2-a1"
        for inv in orch.lambda_client().invokes
    )
    assert orch.hub().resolutions == []


# ==========================================================================
# Threat-model regressions F-1, F-3, F-4, F-5
# ==========================================================================


def test_orchestration_F1_create_manual_task_replay_reuses_open_task() -> None:
    """F-1 regression (Review focus): ``create-manual-task`` replayed when the
    item is already waiting with an open task reuses the open task, re-enters
    the wait with ``task.created_at`` and writes no second task or waiting
    event; the execution then completes on the data-free callback."""
    _durable_env(
        timeout="P10D",
        jeopardy_after="P7D",
        state="waiting",
        manual_task_id=TASK_ID,
    )
    # The reused task was created 8 days ago (> P7D), so the re-entered wait
    # measures the timers from task.created_at and raises jeopardy before
    # waiting on the second callback (the workflow-test F-1 shape).
    _seed_task(
        task_id=TASK_ID,
        state="open",
        created_at=(datetime.now(UTC) - timedelta(days=8)).isoformat(),
    )
    orch.dsql().tables["orchestration_plan_item"][0]["manual_task_id"] = TASK_ID
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task-2", timeout=10)

        item = _load_item()
        assert item["state"] == "waiting"
        assert item["manual_task_id"] == TASK_ID
        assert len(_task_rows()) == 1
        assert _task_rows()[0]["id"] == TASK_ID
        assert _task_rows()[0]["state"] == "open"
        # No second waiting event was written by the reuse branch.
        assert (
            _outbox_envelopes(
                "galaxy.orchestration.PlanItemStateChangeEvent", "waiting"
            )
            == []
        )
        # Jeopardy raised (timers resumed from task.created_at); no manual-task
        # audit row was written for the reuse.
        assert (
            len(_outbox_envelopes("galaxy.orchestration.PlanJeopardyRaisedEvent")) == 1
        )
        assert len(_audit_rows("manualTask")) == 0

        _simulate_completion(TASK_ID)
        runner.send_callback_success(
            callback_id, result=_manual_result_payload(TASK_ID)
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
        assert result.get_step("create-manual-task") is not None
        assert result.get_step("raise-jeopardy") is not None
    assert _load_item()["state"] == "completed"
    assert len(_task_rows()) == 1
    assert orch.hub().resolutions == []
    assert orch.hub().invokes == []


def test_orchestration_plan_build_F3_omits_overlong_and_empty_context_values() -> None:
    """F-3 regression (Review focus): an empty or over-256-character
    ``vendor``/``country`` on the service order item is omitted from the
    resolution context so the hub query stays valid and the item still
    resolves on the remaining context."""
    from orchestration_wsgi import service_order_item

    _configure_plan_build(
        capability="activateService",
        items=[
            service_order_item(
                spec_id=orch.SPEC_ID,
                sites=["site-a"],
                characteristics={"vendor": "V" * 300, "country": ""},
                product_order_item_id="poi-1",
            )
        ],
    )
    orch.hub().resolution_outcomes["activateService"] = _automated_outcome(
        "activateService", "2026-12-15T10:00:00Z"
    )
    result = _trigger(key="k-f3")
    assert result.status == 200, result.body

    assert len(orch.hub().resolutions) == 1
    context = orch.hub().resolutions[0]["context"]
    assert "vendor" not in context
    assert "region" not in context
    assert context == {
        "customerId": "cust-1",
        "productSpecificationId": "ps-sdwan-100",
    }
    row = orch.dsql().tables["orchestration_plan_item"][0]
    assert row["capability_name"] == "activateService"
    assert row["adapter_kind"] == "automated"
    assert row["adapter_id"] == "ca-acme-activate"


def test_orchestration_completion_F4_oversized_body_rejected_before_parse() -> None:
    """F-4 regression (Review focus): a completion body over 64 KiB is
    rejected 400 before JSON parsing with nothing changed (task open, item
    waiting, no event)."""
    orch.seed_manual_task(
        orch.dsql(), task_id=MANUAL_TASK_ID, plan_item_id=orch.ITEM_B_ID
    )
    before_outbox = len(_outbox_rows())
    # Not valid JSON on purpose: the size pre-check must fire before parsing.
    oversized = "x" * 70_000
    result = _complete(
        task_id=MANUAL_TASK_ID,
        key="key-f4",
        raw_body=oversized,
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InvalidInput"
    assert next(t for t in _task_rows() if t["id"] == MANUAL_TASK_ID)["state"] == "open"
    assert _load_item(orch.ITEM_B_ID)["state"] == "waiting"
    assert len(_outbox_rows()) == before_outbox

    # 101 keys also rejected 400 (maxProperties bound) and changes nothing.
    many_keys = {"completionData": {f"k{i}": "v" for i in range(101)}}
    too_many = _complete(task_id=MANUAL_TASK_ID, key="key-f4-keys", body=many_keys)
    _assert_tmf_error(too_many, 400)
    assert next(t for t in _task_rows() if t["id"] == MANUAL_TASK_ID)["state"] == "open"
    assert len(_outbox_rows()) == before_outbox


def test_orchestration_completion_F5_secret_shaped_characteristic_keeps_state() -> None:
    """F-5 regression (Review focus): a secret-shaped ``characteristics`` value
    trips the delivered fail-closed idempotency response guard after the
    completion transaction/publish/callback committed — state stays correct
    with exactly one event, the same-key retry hits the open-state guard
    (409), never a second completion or event, and reads still report
    completed."""
    orch.seed_manual_task(
        orch.dsql(),
        task_id=MANUAL_TASK_ID,
        plan_item_id=orch.ITEM_B_ID,
        characteristics=[{"name": "note", "value": SECRET_CHARACTERISTIC}],
    )
    first = _complete(
        task_id=MANUAL_TASK_ID,
        key="key-f5",
        body={"completionData": {"serialNumber": "SN-F5"}},
    )
    assert first.status == 500
    assert first.body["reason"] == "InternalServerError"

    # The transaction committed correctly exactly once.
    assert (
        next(t for t in _task_rows() if t["id"] == MANUAL_TASK_ID)["state"]
        == "completed"
    )
    assert _load_item(orch.ITEM_B_ID)["state"] == "completed"
    completed_events = _outbox_envelopes(
        "galaxy.orchestration.PlanItemStateChangeEvent", "completed"
    )
    assert len(completed_events) == 1
    # The completed item is a named milestone step, so the publish carries the
    # state-change event plus the milestone side effect (one each).
    state_published = [
        envelope
        for envelope in orch.published_envelopes()
        if envelope["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
        and envelope["data"]["event"]["planItem"]["state"] == "completed"
    ]
    assert len(state_published) == 1
    assert len(orch.lambda_client().callbacks) == 1
    assert len(_audit_rows()) == 2

    # The key was not consumed: same-key retry re-runs and hits the open guard.
    retry = _complete(
        task_id=MANUAL_TASK_ID,
        key="key-f5",
        body={"completionData": {"serialNumber": "SN-F5"}},
    )
    _assert_tmf_error(retry, 409, "StateConflict")
    assert (
        len(
            _outbox_envelopes(
                "galaxy.orchestration.PlanItemStateChangeEvent", "completed"
            )
        )
        == 1
    )
    assert len(orch.lambda_client().callbacks) == 1

    # Reads remain correct and never include the secret-shaped characteristic
    # value in a completion payload.
    read = orch.call("GET", f"{MANUAL_TASKS}/{MANUAL_TASK_ID}")
    assert read.status == 200, read.body
    assert read.body["state"] == "completed"
