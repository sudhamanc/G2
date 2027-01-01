"""Unit tests for the manual-task reads and completion command (task 3.7).

Covers the spec scenarios: "Manual fallback runs a capability as a manual task"
(the ``manualTask`` resource shape), "Manual task completion captures completion
data and advances the plan", "Manual task completion commands are validated,
authorized and idempotent" and the threat-model items F-4 (early raw-body /
``Content-Length`` size pre-check before JSON parsing), F-5 (the delivered
fail-closed idempotency response guard after a committed completion) and
V-7/V-8 (completion-data confinement, single completed event, data-free
callback, no publish/callback on rejection).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import item_execution, repository, router

from .conftest import (
    ITEM_ID,
    PATTERN_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SERVICE_ORDER_ITEM_ID,
    resolved_pattern,
    seed_item,
    seed_plan,
    service_order,
)
from .principals import ADMIN, ORDER_OPERATIONS, PM

BASE = "/tmf-api/processFlowManagement/v4"
TASK_ID = "c3d4e5f6-0000-4000-8000-0000000000e7"
TASK_ID_2 = "c3d4e5f6-0000-4000-8000-0000000000e8"
TASK_ID_3 = "c3d4e5f6-0000-4000-8000-0000000000e9"
UNKNOWN_TASK_ID = "00000000-0000-4000-8000-0000000000ff"
SENTINEL = "SENTINEL-COMPLETION-DATA-7h2k9q"
SECRET_CHARACTERISTIC = "Bearer abcdefghijklmnopqrstuvwxyz"
VALID_BODY: dict[str, Any] = {"completionData": {"serialNumber": "SN-12345"}}
MANUAL_ROUTING: dict[str, Any] = {
    "capability_name": "provisionDevice",
    "adapter_kind": "manual",
    "adapter_id": None,
    "routing_rule_id": None,
    "resolved_system_id": None,
    "resolved_operation": None,
    "resolved_completion_mode": None,
    "resolved_at": "2026-12-20T00:00:00+00:00",
    "manual_task_id": TASK_ID,
    "completion_data": None,
}
IDENTITY_FIELDS = {
    "id",
    "href",
    "@type",
    "state",
    "planItemId",
    "planId",
    "productOrderId",
    "serviceOrderId",
    "serviceOrderItemId",
    "capability",
    "characteristics",
    "createdAt",
    "updatedAt",
}


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _headers(result: dict[str, Any]) -> dict[str, str]:
    return {key.lower(): value for key, value in result["headers"].items()}


#: The events one manual completion publishes (no milestone, no jeopardy).
COMPLETION_EVENTS = ["PlanItemStateChangeEvent", "PlanItemDateChangeEvent"]


def _seed_manual_task(
    dsql: Any,
    *,
    task_id: str = TASK_ID,
    plan_item_id: str = ITEM_ID,
    plan_id: str = PLAN_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    service_order_item_id: str = SERVICE_ORDER_ITEM_ID,
    site_id: str | None = "site-hq",
    capability: str = "provisionDevice",
    state: str = "open",
    characteristics: list[dict[str, Any]] | None = None,
    created_at: str = "2026-12-20T09:00:00+00:00",
    updated_at: str = "2026-12-20T09:00:00+00:00",
    completed_at: str | None = None,
    completed_by: str | None = None,
) -> None:
    dsql.seed(
        "orchestration_manual_task",
        [
            {
                "id": task_id,
                "plan_item_id": plan_item_id,
                "plan_id": plan_id,
                "product_order_id": product_order_id,
                "service_order_id": service_order_id,
                "service_order_item_id": service_order_item_id,
                "site_id": site_id,
                "capability": capability,
                "state": state,
                "characteristics": (
                    characteristics
                    if characteristics is not None
                    else [{"name": "model", "value": "X100"}]
                ),
                "completed_at": completed_at,
                "completed_by": completed_by,
                "created_at": created_at,
                "updated_at": updated_at,
            }
        ],
    )


def _seed_manual_item(
    dsql: Any,
    *,
    item_id: str = ITEM_ID,
    state: str = "waiting",
    callback_id: str | None = "cb-1",
    jeopardy: bool = False,
    ponr: bool = False,
    past_ponr: bool = False,
    step_name: str | None = None,
    due_date: str | None = None,
    sla_basis_date: str | None = None,
    task_id: str = TASK_ID,
    capability: str = "provisionDevice",
    plan_id: str = PLAN_ID,
) -> None:
    seed_item(
        dsql,
        item_id=item_id,
        plan_id=plan_id,
        state=state,
        callback_id=callback_id,
        jeopardy=jeopardy,
        ponr=ponr,
        past_ponr=past_ponr,
        step_name=step_name,
        due_date=due_date,
    )
    dsql.tables["orchestration_plan_item"][-1].update(
        {**MANUAL_ROUTING, "capability_name": capability, "manual_task_id": task_id}
    )
    if sla_basis_date is not None:
        dsql.tables["orchestration_plan_item"][-1].update(
            {"sla_basis_date": sla_basis_date, "sla_basis_source": "committed"}
        )


@pytest.fixture(autouse=True)
def _authorized(as_caller: Any, vp: Any) -> None:
    """Every test runs as an authorized order-operations caller unless the
    test stages its own caller/decision."""
    as_caller(ORDER_OPERATIONS)


@pytest.fixture
def waiting_manual(dsql: Any) -> None:
    """A plan with one waiting manual item and its open task."""
    seed_plan(dsql)
    _seed_manual_item(dsql)
    _seed_manual_task(dsql)


def _completion_event(
    *,
    body: Any = VALID_BODY,
    key: str | None = "key-7",
    task_id: str = TASK_ID,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    merged = dict(headers or {})
    if key is not None:
        merged.setdefault("Idempotency-Key", key)
    return make_api_event(
        method="POST",
        path=f"{BASE}/manualTask/{task_id}/completion",
        headers=merged,
        body=body,
    )


@pytest.fixture
def raise_missing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_401(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_401)


# ==========================================================================
# GET /manualTask — list ordering, filters, paging, fields=
# ==========================================================================


def test_list_manual_tasks_orders_created_at_desc_then_id_desc(dsql: Any) -> None:
    """Spec/design: the collection is newest-first with ``id DESC`` as the
    deterministic tie-breaker (multi-key ORDER BY via the extended FakeDSQL)."""
    _seed_manual_task(dsql, task_id=TASK_ID_2, created_at="2027-01-02T00:00:00+00:00")
    _seed_manual_task(dsql, task_id=TASK_ID_3, created_at="2027-01-02T00:00:00+00:00")
    _seed_manual_task(dsql, task_id=TASK_ID, created_at="2027-01-03T00:00:00+00:00")
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert [task["id"] for task in body] == [TASK_ID, TASK_ID_3, TASK_ID_2]
    headers = _headers(result)
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "3"
    for task in body:
        assert task["@type"] == "ManualTask"
        assert task["href"] == f"{BASE}/manualTask/{task['id']}"
        assert task["state"] == "open"
        assert task["capability"] == "provisionDevice"
        assert task["planItemId"] == ITEM_ID
        assert task["productOrderId"] == PRODUCT_ORDER_ID
        assert task["serviceOrderId"] == SERVICE_ORDER_ID
        assert task["serviceOrderItemId"] == SERVICE_ORDER_ITEM_ID
        assert task["siteId"] == "site-hq"
        assert task["characteristics"] == [{"name": "model", "value": "X100"}]
        assert task["createdAt"]
        assert task["updatedAt"]
        # The ManualTask resource never carries completion data.
        assert "completionData" not in task
        assert "completedAt" not in task
        assert "completedBy" not in task


def test_list_manual_tasks_filters_and_paging(dsql: Any) -> None:
    """Filters ``state`` / ``orderId`` / ``capability`` and TMF630 paging with
    ``X-Total-Count`` / ``X-Result-Count``."""
    _seed_manual_task(
        dsql,
        task_id=TASK_ID,
        plan_item_id="9a8b7c6d-0000-4000-8000-000000000001",
        state="open",
        capability="provisionDevice",
        product_order_id=PRODUCT_ORDER_ID,
    )
    _seed_manual_task(
        dsql,
        task_id=TASK_ID_2,
        plan_item_id="9a8b7c6d-0000-4000-8000-000000000002",
        state="completed",
        capability="activateService",
        product_order_id="a1b2c3d4-0000-4000-8000-000000000002",
    )
    _seed_manual_task(
        dsql,
        task_id=TASK_ID_3,
        plan_item_id="9a8b7c6d-0000-4000-8000-000000000003",
        state="open",
        capability="activateService",
        product_order_id=PRODUCT_ORDER_ID,
    )

    def call(query: str, caller: Any = None) -> Any:
        return router.handler(
            make_api_event(
                method="GET",
                path=f"{BASE}/manualTask",
                query_string=query,
            ),
            None,
        )

    only_open = call("state=open")
    assert only_open["statusCode"] == 200
    assert {task["id"] for task in _body(only_open)} == {TASK_ID, TASK_ID_3}

    by_order = call(f"orderId={PRODUCT_ORDER_ID}")
    assert {task["id"] for task in _body(by_order)} == {TASK_ID, TASK_ID_3}

    by_capability = call("capability=activateService")
    assert {task["id"] for task in _body(by_capability)} == {TASK_ID_2, TASK_ID_3}

    combined = call(f"state=open&orderId={PRODUCT_ORDER_ID}&capability=activateService")
    assert [task["id"] for task in _body(combined)] == [TASK_ID_3]

    first_page = call("offset=0&limit=1")
    assert first_page["statusCode"] == 200
    assert len(_body(first_page)) == 1
    assert _headers(first_page)["x-total-count"] == "3"
    assert _headers(first_page)["x-result-count"] == "1"
    second_page = call("offset=1&limit=1")
    assert len(_body(second_page)) == 1
    assert _body(second_page)[0]["id"] != _body(first_page)[0]["id"]


@pytest.mark.parametrize(
    "query",
    [
        "state=bogus",
        "state=",
        "capability=BadName",
        "capability=activate_service",
        "capability=",
        "capability=" + "a" * 65,
        "orderId=" + "x" * 129,
        "offset=-1",
        "limit=0",
        "limit=101",
        "limit=abc",
        "limit=",
        "offset=",
        "fields=bogusAttr",
    ],
)
def test_list_manual_tasks_invalid_query_is_400(dsql: Any, query: str) -> None:
    _seed_manual_task(dsql)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask", query_string=query),
        None,
    )
    assert result["statusCode"] == 400, query
    body = _body(result)
    assert body["code"] == "400"
    assert body["reason"] == "InvalidInput"
    if query.startswith(("capability=", "fields=", "state=", "orderId=")):
        assert body.get("message")


def test_list_manual_tasks_fields_selection_keeps_identity(dsql: Any) -> None:
    _seed_manual_task(
        dsql,
        state="completed",
        completed_at="2026-12-21T11:00:00+00:00",
        completed_by="ops-sub",
    )
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/manualTask",
            query_string="fields=siteId,completedBy",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)[0]
    assert set(body) == IDENTITY_FIELDS | {"siteId", "completedBy"}
    assert body["id"] == TASK_ID


# ==========================================================================
# GET /manualTask/{id}
# ==========================================================================


def test_retrieve_manual_task(dsql: Any) -> None:
    _seed_manual_task(dsql, state="open")
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == TASK_ID
    assert body["state"] == "open"
    assert body["capability"] == "provisionDevice"
    assert body["characteristics"] == [{"name": "model", "value": "X100"}]
    assert "completedAt" not in body
    assert "completedBy" not in body
    assert "completionData" not in body


def test_retrieve_completed_manual_task_reports_completion_metadata(dsql: Any) -> None:
    _seed_manual_task(
        dsql,
        state="completed",
        completed_at="2026-12-21T11:00:00+00:00",
        completed_by="ops-sub",
    )
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "completed"
    assert body["completedAt"] == "2026-12-21T11:00:00+00:00"
    assert body["completedBy"] == "ops-sub"


def test_retrieve_manual_task_never_includes_completion_data(dsql: Any) -> None:
    """Even when the plan item carries completion data, the ManualTask
    resource never exposes it (data confinement, threat-model I-3/V-8)."""
    seed_plan(dsql)
    _seed_manual_item(dsql, state="completed")
    dsql.tables["orchestration_plan_item"][-1]["completion_data"] = {
        "serialNumber": SENTINEL
    }
    _seed_manual_task(
        dsql,
        state="completed",
        completed_at="2026-12-21T11:00:00+00:00",
        completed_by="ops-sub",
    )
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"), None
    )
    assert result["statusCode"] == 200
    assert SENTINEL not in result["body"]
    assert "completionData" not in _body(result)


def test_retrieve_manual_task_fields_selection(dsql: Any) -> None:
    _seed_manual_task(
        dsql,
        state="completed",
        completed_at="2026-12-21T11:00:00+00:00",
        completed_by="ops-sub",
    )
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/manualTask/{TASK_ID}",
            query_string="fields=completedBy",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert set(body) == IDENTITY_FIELDS | {"completedBy"}
    assert body["id"] == TASK_ID
    assert body["completedBy"] == "ops-sub"
    assert "siteId" not in body


@pytest.mark.parametrize("task_id", [UNKNOWN_TASK_ID, "not-a-uuid"])
def test_retrieve_unknown_or_malformed_manual_task_is_404(
    dsql: Any, task_id: str
) -> None:
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{task_id}"), None
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


# ==========================================================================
# Authorization / authentication / policy-store outage
# ==========================================================================


def test_cpm_is_forbidden_on_manual_task_reads_and_completion(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    """Spec scenario "A caller without orchestration command authorization is
    forbidden" + read denial: a caller holding only customerProjectManager gets
    403 TMF-shaped on list, retrieve and completion, with no change and no
    event."""
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)

    listed = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask"), None
    )
    assert listed["statusCode"] == 403
    assert _body(listed)["reason"] == "Forbidden"

    retrieved = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"), None
    )
    assert retrieved["statusCode"] == 403
    assert _body(retrieved)["reason"] == "Forbidden"

    # Even with invalid completion data: authorization runs before body
    # validation.
    completed = router.handler(_completion_event(body={}, key="key-7"), None)
    assert completed["statusCode"] == 403
    body = _body(completed)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"

    # Nothing changed and nothing was published or signalled.
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"
    assert dsql.tables["orchestration_plan_item"][0]["state"] == "waiting"
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


def test_vp_unavailable_fails_closed_503_on_manual_task_routes(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    waiting_manual: None,
) -> None:
    vp.raises = TimeoutError("vp timeout")

    listed = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask"), None
    )
    assert listed["statusCode"] == 503
    assert _body(listed)["reason"] == "PolicyServiceUnavailable"

    retrieved = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"), None
    )
    assert retrieved["statusCode"] == 503

    # Completion with an invalid body still fails closed at authorization.
    completed = router.handler(_completion_event(body={}, key="key-7"), None)
    assert completed["statusCode"] == 503
    assert _body(completed)["reason"] == "PolicyServiceUnavailable"

    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


def test_missing_token_is_401_on_manual_task_routes(
    raise_missing_token: None,
    dsql: Any,
    waiting_manual: None,
) -> None:
    """Missing token → 401 TMF-shaped on every manualTask route; auth runs
    before authorization and before the body/size validation."""
    routes = [
        make_api_event(method="GET", path=f"{BASE}/manualTask"),
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"),
        _completion_event(body={"completionData": {"a": 1}}, key="key-7"),
        # Oversized malformed body: auth still wins over the F-4 pre-check.
        _completion_event(body="{" + "x" * 70000, key="key-7"),
    ]
    for event in routes:
        result = router.handler(event, None)
        assert result["statusCode"] == 401, event["requestContext"]["http"]["path"]
        body = _body(result)
        assert body["code"]
        assert body["reason"]
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"


def test_reads_authorize_view_orchestration_data_against_manual_task(
    vp: Any, dsql: Any
) -> None:
    _seed_manual_task(dsql)
    router.handler(make_api_event(method="GET", path=f"{BASE}/manualTask"), None)
    listed_call = vp.calls[-1]
    assert listed_call["action"]["actionId"] == "viewOrchestrationData"
    assert listed_call["resource"]["entityType"] == "ManualTask"

    router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"), None
    )
    retrieve_call = vp.calls[-1]
    assert retrieve_call["action"]["actionId"] == "viewOrchestrationData"
    assert retrieve_call["resource"] == {
        "entityType": "ManualTask",
        "entityId": TASK_ID,
    }


def test_completion_authorizes_orchestration_command_on_manual_task(
    vp: Any,
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    result = router.handler(_completion_event(), None)
    assert result["statusCode"] == 200
    call = vp.calls[-1]
    assert call["action"]["actionId"] == "orchestrationCommand"
    assert call["resource"] == {"entityType": "ManualTask", "entityId": TASK_ID}


# ==========================================================================
# POST /manualTask/{id}/completion — happy path and side effects
# ==========================================================================


def test_complete_manual_task_records_data_completes_item_and_emits_one_event(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    """Spec scenario "Completing a manual task records data and starts
    dependents": one OCC transaction completes the task and item, stores the
    completion data on the item only, writes state-only audit entries and
    exactly one completed event; post-commit publish and a data-free callback."""
    event = _completion_event(
        headers={"X-Correlation-Id": "corr-7"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == TASK_ID
    assert body["state"] == "completed"
    assert body["completedBy"] == "ops-sub"
    assert body["completedAt"]
    assert body["characteristics"] == [{"name": "model", "value": "X100"}]
    assert "completionData" not in body
    assert SENTINEL not in result["body"]

    # Task row completed by the verified operator.
    task_row = dsql.tables["orchestration_manual_task"][0]
    assert task_row["state"] == "completed"
    assert task_row["completed_by"] == "ops-sub"
    assert task_row["completed_at"] is not None

    # Item row completed with completion_data recorded (and no completion
    # data anywhere on the manual_task table).
    item_row = dsql.tables["orchestration_plan_item"][0]
    assert item_row["state"] == "completed"
    assert item_row["completion_data"] == {"serialNumber": "SN-12345"}
    assert "completion_data" not in task_row

    # The four-date facts of the completion (add-four-date-model): the actual
    # date is recorded, the forecast equals it and the status is complete.
    assert item_row["actual_date"] is not None
    assert item_row["forecast_date"] == item_row["actual_date"]
    assert item_row["derived_status"] == "complete"

    # Exactly one PlanItemStateChangeEvent(completed, previousState waiting),
    # with the additive capability fields and the correlation/order extensions,
    # plus the one PlanItemDateChangeEvent every completion publishes.
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert [row["event_type"] for row in outbox_rows] == COMPLETION_EVENTS
    envelope = outbox_rows[0]["payload"]
    assert envelope["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
    assert envelope["subject"] == ITEM_ID
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"] == "corr-7"
    plan_item = envelope["data"]["event"]["planItem"]
    assert plan_item["state"] == "completed"
    assert plan_item["previousState"] == "waiting"
    assert plan_item["id"] == ITEM_ID
    assert plan_item["planId"] == PLAN_ID
    assert plan_item["capability"] == "provisionDevice"
    assert plan_item["adapterKind"] == "manual"
    assert plan_item["manualTaskId"] == TASK_ID
    envelope_text = json.dumps(envelope)
    assert "SN-12345" not in envelope_text
    assert "completionData" not in envelope_text

    # Published post-commit (every row).
    assert len(publisher.published) == len(COMPLETION_EVENTS)
    assert publisher.published[0]["subject"] == ITEM_ID

    # Data-free durable callback on the callback id read from the item row.
    assert len(lambda_client.callbacks) == 1
    assert lambda_client.callbacks[0]["CallbackId"] == "cb-1"
    callback_payload = json.loads(lambda_client.callbacks[0]["Result"])
    assert callback_payload == {
        "kind": "result",
        "source": "manualTask",
        "manualTaskId": TASK_ID,
    }
    assert "SN-12345" not in lambda_client.callbacks[0]["Result"].decode("utf-8")

    # Two state-change audit entries (manualTask + planItem), actor = verified
    # operator (sub, human), state changes only — no completion data.
    audits = dsql.tables.get("orchestration_audit_record", [])
    assert len(audits) == 2
    by_type = {row["entity_type"]: row for row in audits}
    manual_audit = by_type["manualTask"]
    assert manual_audit["entity_id"] == TASK_ID
    assert manual_audit["action"] == "stateChange"
    assert manual_audit["actor_id"] == "ops-sub"
    assert manual_audit["actor_type"] == "human"
    assert manual_audit["old_values"] == {"state": "open"}
    assert manual_audit["new_values"] == {"state": "completed"}
    assert manual_audit["context"] == {
        "planItemId": ITEM_ID,
        "planId": PLAN_ID,
        "capability": "provisionDevice",
    }
    item_audit = by_type["planItem"]
    assert item_audit["entity_id"] == ITEM_ID
    assert item_audit["action"] == "stateChange"
    assert item_audit["actor_id"] == "ops-sub"
    assert item_audit["actor_type"] == "human"
    assert item_audit["old_values"] == {"state": "waiting"}
    assert item_audit["new_values"] == {"state": "completed"}
    assert item_audit["context"] == {
        "manualTaskId": TASK_ID,
        "capability": "provisionDevice",
    }
    assert "SN-12345" not in json.dumps(audits, default=str)


def test_complete_manual_task_milestone_and_jeopardy_clear(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    """Delivered completion side effects: a named step emits one milestone
    event; a jeopardy-flagged item clears jeopardy with an event + audit."""
    seed_plan(dsql)
    _seed_manual_item(
        dsql,
        jeopardy=True,
        step_name="Service live",
        due_date="2030-01-01T00:00:00+00:00",
    )
    _seed_manual_task(dsql)
    result = router.handler(_completion_event(), None)
    assert result["statusCode"] == 200

    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == 4
    types = [row["event_type"] for row in outbox_rows]
    assert types.count("PlanItemStateChangeEvent") == 1
    assert types.count("PlanItemDateChangeEvent") == 1
    assert types.count("PlanMilestoneReachedEvent") == 1
    assert types.count("PlanJeopardyClearedEvent") == 1
    by_type = {row["event_type"]: row["payload"] for row in outbox_rows}
    milestone = by_type["PlanMilestoneReachedEvent"]
    assert milestone["subject"] == ITEM_ID
    assert milestone["data"]["event"]["milestone"] == {
        "name": "Service live",
        "stepId": "design-connectivity",
    }
    cleared = by_type["PlanJeopardyClearedEvent"]
    assert cleared["subject"] == ITEM_ID
    assert cleared["data"]["event"]["planItem"]["reason"] == "completed-within-due-date"
    assert cleared["data"]["event"]["planItem"]["capability"] == "provisionDevice"
    assert cleared["data"]["event"]["planItem"]["manualTaskId"] == TASK_ID

    item_row = dsql.tables["orchestration_plan_item"][0]
    assert item_row["jeopardy"] is False
    assert item_row["jeopardy_raised_at"] is None
    assert len(publisher.published) == 4

    audit_actions = [
        (row["entity_type"], row["action"])
        for row in dsql.tables.get("orchestration_audit_record", [])
    ]
    assert ("manualTask", "stateChange") in audit_actions
    assert ("planItem", "stateChange") in audit_actions
    assert ("planItem", "jeopardyCleared") in audit_actions


def test_complete_manual_task_past_due_clears_jeopardy_with_completed_reason(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    seed_plan(dsql)
    _seed_manual_item(
        dsql,
        jeopardy=True,
        due_date="2020-01-01T00:00:00+00:00",
        sla_basis_date="2020-01-01T00:00:00+00:00",
    )
    _seed_manual_task(dsql)
    result = router.handler(_completion_event(), None)
    assert result["statusCode"] == 200
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    cleared = next(
        row["payload"]
        for row in outbox_rows
        if row["event_type"] == "PlanJeopardyClearedEvent"
    )
    assert cleared["data"]["event"]["planItem"]["reason"] == "completed"


def test_complete_manual_task_crosses_ponr_when_step_is_ponr(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    seed_plan(dsql)
    _seed_manual_item(dsql, ponr=True, past_ponr=False)
    _seed_manual_task(dsql)
    result = router.handler(_completion_event(), None)
    assert result["statusCode"] == 200
    item_row = dsql.tables["orchestration_plan_item"][0]
    assert item_row["past_ponr"] is True
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == len(COMPLETION_EVENTS)
    assert outbox_rows[0]["payload"]["data"]["event"]["planItem"]["pastPONR"] is True


def test_completion_without_callback_id_still_completes(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    """The execution may have ended/rolled over: no callback id → warning and
    no send; the committed row and event stay authoritative."""
    seed_plan(dsql)
    _seed_manual_item(dsql, callback_id=None)
    _seed_manual_task(dsql)
    result = router.handler(_completion_event(), None)
    assert result["statusCode"] == 200
    assert lambda_client.callbacks == []
    assert len(dsql.tables.get("orchestration_outbox", [])) == len(COMPLETION_EVENTS)
    assert len(publisher.published) == len(COMPLETION_EVENTS)


# ==========================================================================
# Idempotency (principal-scoped replay)
# ==========================================================================


def test_completion_replay_same_key_returns_original_without_second_event(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    """Spec scenario "Re-submission with the same key returns the original
    result": original 200 body, no second completion, event or callback."""
    event = _completion_event(key="key-7")
    first = router.handler(event, None)
    assert first["statusCode"] == 200
    first_body = json.loads(first["body"])

    second = router.handler(event, None)
    assert second["statusCode"] == 200
    assert json.loads(second["body"]) == first_body

    assert len(dsql.tables.get("orchestration_outbox", [])) == len(COMPLETION_EVENTS)
    assert len(dsql.tables.get("orchestration_audit_record", [])) == 2
    assert len(publisher.published) == len(COMPLETION_EVENTS)
    assert len(lambda_client.callbacks) == 1


def test_completion_replay_is_principal_scoped(
    as_caller: Any,
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    """A different principal's same ``Idempotency-Key`` is not a replay: the
    command re-runs and sees the task no longer open → 409."""
    first = router.handler(_completion_event(key="key-7"), None)
    assert first["statusCode"] == 200

    as_caller(ADMIN)
    second = router.handler(_completion_event(key="key-7"), None)
    assert second["statusCode"] == 409
    assert len(dsql.tables.get("orchestration_outbox", [])) == len(COMPLETION_EVENTS)
    assert len(lambda_client.callbacks) == 1


def test_completion_rejects_without_idempotency_key(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    waiting_manual: None,
) -> None:
    result = router.handler(_completion_event(key=None), None)
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "MissingIdempotencyKey"
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


# ==========================================================================
# Validation matrix and exact validation order
# ==========================================================================


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("no body", None),
        ("missing completionData", {}),
        ("empty object", {"completionData": {}}),
        ("non-object list", {"completionData": [1, 2]}),
        ("null value", {"completionData": None}),
        ("string value", {"completionData": "x"}),
        ("unknown top-level field", {"completionData": {"a": 1}, "bogus": 2}),
        ("too many keys", {"completionData": {f"k{i}": i for i in range(101)}}),
    ],
)
def test_completion_invalid_body_is_400(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
    label: str,
    body: Any,
) -> None:
    result = router.handler(_completion_event(body=body, key="key-7"), None)
    assert result["statusCode"] == 400, label
    error = _body(result)
    assert error["code"] == "400"
    assert error["reason"] == "InvalidInput"
    if label == "unknown top-level field":
        assert "bogus" in error["message"]
    else:
        assert "completionData" in error["message"]
    # Task stays open, item stays waiting, no event, no callback.
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"
    assert dsql.tables["orchestration_plan_item"][0]["state"] == "waiting"
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


def test_completion_accepts_exactly_100_keys(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    body = {"completionData": {f"k{i}": i for i in range(100)}}
    result = router.handler(_completion_event(body=body, key="key-100"), None)
    assert result["statusCode"] == 200
    assert len(dsql.tables["orchestration_plan_item"][0]["completion_data"]) == 100


def test_completion_oversized_body_precheck_before_json_parse_F4(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    """F-4: the raw-body / Content-Length size pre-check rejects > 64 KiB
    before JSON parsing — an oversized malformed body still gets the
    completionData size 400, not a generic JSON parse failure."""
    oversized_valid = json.dumps({"completionData": {"blob": "x" * 70000}})
    oversized_invalid = "{" + "x" * 70000
    for body in (oversized_valid, oversized_invalid):
        result = router.handler(_completion_event(body=body, key="key-7"), None)
        assert result["statusCode"] == 400
        error = _body(result)
        assert error["reason"] == "InvalidInput"
        assert "completionData" in error["message"]
        assert "size" in error["message"] or "65536" in error["message"]

    # The Content-Length header alone triggers the pre-check (F-4).
    result = router.handler(
        _completion_event(
            body={"completionData": {"a": 1}},
            key="key-8",
            headers={"Content-Length": "70000"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "completionData" in _body(result)["message"]

    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"
    assert dsql.tables["orchestration_plan_item"][0]["state"] == "waiting"
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


def test_completion_body_validation_precedes_task_lookup(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    """Exact validation order: body validation (400) runs before the task id
    parse/load (404)."""
    result = router.handler(
        _completion_event(task_id=UNKNOWN_TASK_ID, body={}, key="key-7"), None
    )
    assert result["statusCode"] == 400
    assert "completionData" in _body(result)["message"]


def test_completion_unknown_task_is_404(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    result = router.handler(
        _completion_event(task_id=UNKNOWN_TASK_ID, key="key-7"), None
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert UNKNOWN_TASK_ID in body["message"]
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


def test_completion_malformed_task_id_is_404(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    result = router.handler(_completion_event(task_id="not-a-uuid", key="key-7"), None)
    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"


@pytest.mark.parametrize("state", ["completed", "cancelled"])
def test_completion_non_open_task_is_409(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
    state: str,
) -> None:
    """Spec scenario "Completing a task that is not open is a conflict": 409
    TMF-shaped, no state change, no event."""
    dsql.tables["orchestration_manual_task"][0]["state"] = state
    result = router.handler(_completion_event(key="key-8"), None)
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["code"] == "409"
    assert body["reason"] == "StateConflict"
    assert f"manual task is already {state}" in body["message"]
    assert dsql.tables["orchestration_manual_task"][0]["state"] == state
    assert dsql.tables["orchestration_plan_item"][0]["state"] == "waiting"
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


def test_completion_different_key_on_completed_task_is_409(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    first = router.handler(_completion_event(key="key-7"), None)
    assert first["statusCode"] == 200
    second = router.handler(_completion_event(key="key-8"), None)
    assert second["statusCode"] == 409
    assert len(dsql.tables.get("orchestration_outbox", [])) == len(COMPLETION_EVENTS)
    assert len(publisher.published) == len(COMPLETION_EVENTS)
    assert len(lambda_client.callbacks) == 1


def test_completion_rowcount_zero_rolls_back_the_whole_transaction(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    """The guarded item UPDATE (``WHERE state='waiting'``) returns rowcount 0
    when the item is not waiting → 409 and the whole transaction rolls back
    (the task completion is undone, no audit, no event, no callback)."""
    seed_plan(dsql)
    _seed_manual_item(dsql, state="running")
    _seed_manual_task(dsql)
    result = router.handler(_completion_event(key="key-7"), None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"
    assert dsql.tables["orchestration_manual_task"][0]["completed_by"] is None
    assert dsql.tables.get("orchestration_audit_record", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


# ==========================================================================
# Post-commit failure absorption
# ==========================================================================


def test_completion_publish_failure_is_absorbed(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    publisher.raises = RuntimeError("publish boundary unavailable")
    result = router.handler(_completion_event(key="key-7"), None)
    assert result["statusCode"] == 200
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "completed"
    assert len(dsql.tables.get("orchestration_outbox", [])) == len(COMPLETION_EVENTS)
    assert publisher.published == []
    # The callback is still signalled; the committed row/event are authoritative.
    assert len(lambda_client.callbacks) == 1


def test_completion_callback_send_failure_is_absorbed(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
) -> None:
    lambda_client.raises = RuntimeError("CallbackTimeoutException")
    result = router.handler(_completion_event(key="key-7"), None)
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "completed"
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "completed"
    assert len(publisher.published) == len(COMPLETION_EVENTS)


# ==========================================================================
# Completion-data confinement (I-2 / V-8) and F-5
# ==========================================================================


def test_completion_data_is_confined_and_only_read_by_authorized_job_read(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
    waiting_manual: None,
    caplog: Any,
) -> None:
    from orchestration import reads

    caplog.set_level(logging.DEBUG)
    body = {"completionData": {"serialNumber": SENTINEL}}
    result = router.handler(_completion_event(body=body, key="key-7"), None)
    assert result["statusCode"] == 200
    # Not in the ManualTask response, outbox, audit, callback or logs.
    assert SENTINEL not in result["body"]
    assert "completionData" not in _body(result)
    assert SENTINEL not in json.dumps(
        dsql.tables.get("orchestration_outbox", []), default=str
    )
    assert SENTINEL not in json.dumps(
        dsql.tables.get("orchestration_audit_record", []), default=str
    )
    assert SENTINEL not in lambda_client.callbacks[0]["Result"].decode("utf-8")
    assert SENTINEL not in caplog.text
    assert "completionData" not in caplog.text
    # Returned only by the authorized job read.
    job = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert job["statusCode"] == 200
    assert _body(job).get("completionData") == {"serialNumber": SENTINEL}


def test_F5_secret_shaped_characteristic_after_commit_keeps_state_and_one_event(
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    """F-5: a secret-shaped ``characteristics`` value in the completion
    response trips the delivered fail-closed idempotency response guard after
    the transaction, publish and callback have committed. The committed state
    stays correct with exactly one event; the key is not consumed, so a
    same-key retry re-runs and sees the task already completed (409) — never a
    second completion or event. A subsequent read reports the task completed."""
    seed_plan(dsql)
    _seed_manual_item(dsql)
    _seed_manual_task(
        dsql,
        characteristics=[{"name": "note", "value": SECRET_CHARACTERISTIC}],
    )

    first = router.handler(_completion_event(key="key-f5"), None)
    assert first["statusCode"] == 500
    assert _body(first)["reason"] == "InternalServerError"

    # The transaction committed correctly exactly once.
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "completed"
    assert dsql.tables["orchestration_plan_item"][0]["state"] == "completed"
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == len(COMPLETION_EVENTS)
    assert outbox_rows[0]["event_type"] == "PlanItemStateChangeEvent"
    assert len(publisher.published) == len(COMPLETION_EVENTS)
    assert len(lambda_client.callbacks) == 1
    assert len(dsql.tables.get("orchestration_audit_record", [])) == 2

    # The key was not consumed: same-key retry re-runs and hits the open guard.
    retry = router.handler(_completion_event(key="key-f5"), None)
    assert retry["statusCode"] == 409
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "completed"
    assert len(dsql.tables.get("orchestration_outbox", [])) == len(COMPLETION_EVENTS)
    assert len(lambda_client.callbacks) == 1

    # Reads remain correct (reads are never idempotency-guarded).
    read = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{TASK_ID}"), None
    )
    assert read["statusCode"] == 200
    assert _body(read)["state"] == "completed"


# ==========================================================================
# Site on the manual-task surface (bind-plan-items-to-their-site task 1.3)
# ==========================================================================


def _seed_manual_creation_item(dsql: Any, *, site_id: str | None) -> None:
    """A plan with one running manual-adapter item (no open task yet)
    recording ``site_id`` — the state ``create-manual-task`` transitions."""
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, state="running", site_id=site_id)
    dsql.tables["orchestration_plan_item"][-1].update(
        {**MANUAL_ROUTING, "capability_name": "provisionDevice", "manual_task_id": None}
    )


def _load_manual_context(
    upstream: Any, catalog: Any, *, attempt: int = 1
) -> dict[str, Any]:
    """Run the delivered ``load-context`` step for the seeded manual item so
    the context carries the stored site, as the durable execution does."""
    upstream.orders[SERVICE_ORDER_ID] = service_order()
    catalog.patterns[PATTERN_ID] = resolved_pattern()
    return item_execution._make_load_context(
        ITEM_ID,
        1,
        attempt,
        f"plan-item-g1-a{attempt}",
        "arn:aws:lambda:us-east-2:123456789012:function:galaxy-dev-orchestration-plan-item:live",
    )(None)


def test_orchestration__manual_task_carries_site__manual_task_created_for_item_recording_site_reports_it(
    dsql: Any, upstream: Any, catalog: Any
) -> None:
    """R3.6: a manual task created for an item recording ``site-a`` exists
    ``open`` and reports ``siteId`` ``site-a`` with the plan-item, order and
    service-order-item references."""
    _seed_manual_creation_item(dsql, site_id="site-a")
    ctx = _load_manual_context(upstream, catalog, attempt=1)
    assert ctx["site_id"] == "site-a"
    created = item_execution._make_create_manual_task(ctx)(None)
    assert created["created"] is True
    task_id = str(created["task_id"])

    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{task_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == task_id
    assert body["state"] == "open"
    assert body["siteId"] == "site-a"
    assert body["planItemId"] == ITEM_ID
    assert body["planId"] == PLAN_ID
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["serviceOrderId"] == SERVICE_ORDER_ID
    assert body["serviceOrderItemId"] == SERVICE_ORDER_ITEM_ID


def test_orchestration__manual_task_carries_site__retry_creates_a_fresh_task_with_the_same_site(
    dsql: Any, upstream: Any, catalog: Any
) -> None:
    """R3.6: after a fallout cancels the open task, the retry re-runs
    ``create-manual-task`` for the next attempt and creates a fresh open task
    carrying the same recorded site."""
    _seed_manual_creation_item(dsql, site_id="site-a")
    ctx = _load_manual_context(upstream, catalog, attempt=1)
    first = item_execution._make_create_manual_task(ctx)(None)
    assert first["created"] is True
    first_task_id = str(first["task_id"])

    assert repository.cancel_open_manual_task_for_item(dsql, ITEM_ID)
    dsql.tables["orchestration_plan_item"][-1]["state"] = "fallout"
    assert repository.retry_item(dsql, ITEM_ID, attempt=2, clear_execution_stamp=False)
    ctx2 = _load_manual_context(upstream, catalog, attempt=2)
    assert ctx2["site_id"] == "site-a"
    second = item_execution._make_create_manual_task(ctx2)(None)
    assert second["created"] is True
    second_task_id = str(second["task_id"])
    assert second_task_id != first_task_id

    old = repository.load_manual_task(dsql, first_task_id)
    assert old is not None and old["state"] == "cancelled"
    new = repository.load_manual_task(dsql, second_task_id)
    assert new is not None and new["state"] == "open"
    open_tasks = [
        task
        for task in dsql.tables["orchestration_manual_task"]
        if task["state"] == "open"
    ]
    assert len(open_tasks) == 1

    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{second_task_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "open"
    assert body["siteId"] == "site-a"


def test_orchestration__manual_task_carries_site__item_without_a_site_yields_a_task_with_no_site_id(
    dsql: Any, upstream: Any, catalog: Any
) -> None:
    """R3.6: an item stored without a site yields an open manual task that
    reports no ``siteId`` attribute."""
    _seed_manual_creation_item(dsql, site_id=None)
    ctx = _load_manual_context(upstream, catalog, attempt=1)
    assert ctx["site_id"] is None
    created = item_execution._make_create_manual_task(ctx)(None)
    assert created["created"] is True
    task_id = str(created["task_id"])

    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{task_id}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == task_id
    assert body["state"] == "open"
    assert "siteId" not in body
