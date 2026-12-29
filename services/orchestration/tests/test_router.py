"""Unit tests for the router dispatch + auth wiring (task 4.1).

Covers: dispatch of every route (the 14 operations), the TMF-shaped 401 with
no state change, the 403 for an authenticated caller without the applicable
action (incl. a customerProjectManager-role caller on reads **and** commands
— m-1129/TM-ORCH-01), the 503 when the policy service is unavailable (fail
closed) and the unknown-route 404.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import router

from .conftest import (
    ITEM_ID,
    PATTERN_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SPEC_ID,
    default_steps,
    resolved_pattern,
    seed_fallout_task,
    seed_item,
    seed_plan,
    service_order,
    service_order_item,
)
from .principals import ORDER_OPERATIONS, PM

BASE = "/tmf-api/processFlowManagement/v4"
TASK_ID = "c3d4e5f6-0000-4000-8000-00000000000d"
MANUAL_TASK_ID = "c3d4e5f6-0000-4000-8000-0000000000e7"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _product_order() -> dict[str, Any]:
    """A product-order read shape for plan building (task 3.4 reads the order
    once for the acceptance anchor, requested date and dependency edges)."""
    return {
        "id": PRODUCT_ORDER_ID,
        "creationDate": "2027-01-15T00:00:00+00:00",
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
        "productOrderItem": [{"id": "1"}],
    }


# ==========================================================================
# Dispatch of every route
# ==========================================================================


@pytest.mark.parametrize(
    ("method", "path"),
    [
        # The 8 reads (TMF701 surface + falloutTask + orderStatus).
        ("GET", f"{BASE}/processFlow"),
        ("GET", f"{BASE}/processFlow/{PLAN_ID}"),
        ("GET", f"{BASE}/processFlow/{PLAN_ID}/job"),
        ("GET", f"{BASE}/job"),
        ("GET", f"{BASE}/job/{ITEM_ID}"),
        ("GET", f"{BASE}/falloutTask"),
        ("GET", f"{BASE}/falloutTask/{TASK_ID}"),
        ("GET", f"{BASE}/orderStatus/{PRODUCT_ORDER_ID}"),
        # The 6 commands.
        ("POST", f"{BASE}/planBuildingTrigger"),
        ("POST", f"{BASE}/processFlow/{PLAN_ID}/amendment"),
        ("POST", f"{BASE}/processFlow/{PLAN_ID}/cancellation"),
        ("POST", f"{BASE}/processFlow/{PLAN_ID}/hold"),
        ("POST", f"{BASE}/processFlow/{PLAN_ID}/unhold"),
        ("POST", f"{BASE}/falloutTask/{TASK_ID}/actions"),
        # The manual-task reads and completion command (add-capability-registry).
        ("GET", f"{BASE}/manualTask"),
        ("GET", f"{BASE}/manualTask/{MANUAL_TASK_ID}"),
        ("POST", f"{BASE}/manualTask/{MANUAL_TASK_ID}/completion"),
    ],
)
def test_every_route_dispatches_to_a_handler(method: str, path: str) -> None:
    """Every contract route (the 14 operations) dispatches to its per-route
    handler — a known route is never the router's unknown-route 404."""
    assert router._match_handler(path, method) is not None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE}/bogusResource"),
        ("DELETE", f"{BASE}/processFlow"),
        ("POST", f"{BASE}/processFlow"),  # no direct create
        ("GET", f"{BASE}/processFlow/{PLAN_ID}/hold"),  # hold is POST-only
        ("PUT", f"{BASE}/job"),
        ("POST", f"{BASE}/job"),  # no create
        ("GET", f"{BASE}/planBuildingTrigger"),  # trigger is POST-only
        ("POST", f"{BASE}/falloutTask/{TASK_ID}"),  # no direct action path
        ("GET", f"{BASE}/orderStatus"),  # orderId is required
        ("POST", f"{BASE}/processFlow/{PLAN_ID}/bogusAction"),
        ("GET", f"{BASE}/processFlow/{PLAN_ID}/job/extra"),
        ("POST", f"{BASE}/manualTask"),  # no direct create
        ("DELETE", f"{BASE}/manualTask/{MANUAL_TASK_ID}"),  # read/complete only
        ("GET", f"{BASE}/manualTask/{MANUAL_TASK_ID}/completion"),  # POST-only
        ("POST", f"{BASE}/manualTask/{MANUAL_TASK_ID}/bogusAction"),
    ],
)
def test_unmatched_routes_have_no_handler(method: str, path: str) -> None:
    assert router._match_handler(path, method) is None


def test_unknown_route_is_tmf_404(as_caller: Any, dsql: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/bogusResource"), None
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert body["code"]
    assert body["reason"]


def test_unknown_method_on_a_known_path_is_404(as_caller: Any, dsql: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="DELETE", path=f"{BASE}/processFlow"), None
    )
    assert result["statusCode"] == 404


# ==========================================================================
# End-to-end dispatch (the router reaches the real handlers)
# ==========================================================================


def test_router_reaches_the_read_handler(as_caller: Any, vp: Any, dsql: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    seed_item(dsql)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["id"] == PLAN_ID


def test_router_reaches_the_command_handler(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(ORDER_OPERATIONS)
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order()
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/planBuildingTrigger",
            headers={"Idempotency-Key": "trigger-1"},
            body={"serviceOrderId": SERVICE_ORDER_ID},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert len(dsql.tables.get("orchestration_plan", [])) == 1


def _seed_manual_task_row(
    dsql: Any, *, task_id: str = MANUAL_TASK_ID, state: str = "open"
) -> None:
    dsql.seed(
        "orchestration_manual_task",
        [
            {
                "id": task_id,
                "plan_item_id": ITEM_ID,
                "plan_id": PLAN_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "service_order_item_id": "soi-1",
                "site_id": "site-hq",
                "capability": "provisionDevice",
                "state": state,
                "characteristics": [{"name": "model", "value": "X100"}],
                "completed_at": None,
                "completed_by": None,
                "created_at": "2026-12-20T09:00:00+00:00",
                "updated_at": "2026-12-20T09:00:00+00:00",
            }
        ],
    )


def _seed_manual_item_row(dsql: Any) -> None:
    seed_item(dsql, state="waiting", callback_id="cb-1")
    dsql.tables["orchestration_plan_item"][-1].update(
        {
            "capability_name": "provisionDevice",
            "adapter_kind": "manual",
            "manual_task_id": MANUAL_TASK_ID,
        }
    )


def test_router_reaches_the_manual_task_read_handlers(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    _seed_manual_task_row(dsql)
    listed = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask"), None
    )
    assert listed["statusCode"] == 200
    body = _body(listed)
    assert len(body) == 1
    assert body[0]["id"] == MANUAL_TASK_ID
    retrieved = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask/{MANUAL_TASK_ID}"), None
    )
    assert retrieved["statusCode"] == 200
    assert _body(retrieved)["id"] == MANUAL_TASK_ID


def test_router_reaches_the_manual_task_completion_handler(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    as_caller(ORDER_OPERATIONS)
    seed_plan(dsql)
    _seed_manual_item_row(dsql)
    _seed_manual_task_row(dsql)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/manualTask/{MANUAL_TASK_ID}/completion",
            headers={"Idempotency-Key": "key-7"},
            body={"completionData": {"serialNumber": "SN-12345"}},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "completed"
    assert [r["event_type"] for r in dsql.tables.get("orchestration_outbox", [])] == [
        "PlanItemStateChangeEvent",
        "PlanItemDateChangeEvent",
    ]


def test_customer_project_manager_is_forbidden_on_manual_task_routes(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    moto_table: Any,
) -> None:
    seed_plan(dsql)
    _seed_manual_item_row(dsql)
    _seed_manual_task_row(dsql)
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    listed = router.handler(
        make_api_event(method="GET", path=f"{BASE}/manualTask"), None
    )
    assert listed["statusCode"] == 403
    completed = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/manualTask/{MANUAL_TASK_ID}/completion",
            headers={"Idempotency-Key": "key-7"},
            body={"completionData": {"serialNumber": "SN-12345"}},
        ),
        None,
    )
    assert completed["statusCode"] == 403
    assert dsql.tables["orchestration_manual_task"][0]["state"] == "open"
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert lambda_client.callbacks == []


# ==========================================================================
# Authentication (TM-02 — required-by-default on every route)
# ==========================================================================


@pytest.fixture
def raise_missing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_401(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_401)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE}/processFlow"),
        ("GET", f"{BASE}/processFlow/{PLAN_ID}"),
        ("GET", f"{BASE}/job"),
        ("GET", f"{BASE}/falloutTask"),
        ("GET", f"{BASE}/orderStatus/{PRODUCT_ORDER_ID}"),
        ("POST", f"{BASE}/planBuildingTrigger"),
        ("POST", f"{BASE}/processFlow/{PLAN_ID}/hold"),
        ("POST", f"{BASE}/falloutTask/{TASK_ID}/actions"),
        ("GET", f"{BASE}/manualTask"),
        ("GET", f"{BASE}/manualTask/{MANUAL_TASK_ID}"),
        ("POST", f"{BASE}/manualTask/{MANUAL_TASK_ID}/completion"),
    ],
)
def test_missing_token_is_401_tmf_shape_on_every_route(
    method: str,
    path: str,
    raise_missing_token: None,
    dsql: Any,
) -> None:
    """Spec scenario "Unauthenticated command is rejected": a client without
    a token is rejected 401 TMF-shaped (code + reason non-empty) on every
    route, with no state change."""
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    seed_fallout_task(dsql)
    result = router.handler(
        make_api_event(
            method=method,
            path=path,
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"} if method == "POST" else None,
        ),
        None,
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"]
    assert body["reason"]
    # No state change: the plan/item/task are untouched.
    assert dsql.tables["orchestration_plan"][0]["state"] == "active"
    assert dsql.tables["orchestration_plan_item"][0]["state"] == "fallout"
    assert dsql.tables["orchestration_fallout_task"][0]["state"] == "open"
    assert dsql.tables.get("orchestration_outbox", []) == []


# ==========================================================================
# Authorization (D14, m-1129 / TM-ORCH-01 — fail closed)
# ==========================================================================


def test_customer_project_manager_is_forbidden_on_reads(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    """Spec scenario "Caller without read authorization cannot read": a
    customerProjectManager-role caller gets 403 TMF-shaped on reads and no
    data is returned."""
    seed_plan(dsql)
    seed_item(dsql)
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow"), None
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"


def test_customer_project_manager_is_forbidden_on_commands(
    as_caller: Any, vp: Any, dsql: Any, moto_table: Any
) -> None:
    """Spec scenario "Caller without orchestration authorization is
    forbidden": the same caller is 403 on commands too, and the plan is
    unchanged."""
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    seed_fallout_task(dsql)
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    # The plan is unchanged: the task is still open, nothing published.
    assert dsql.tables["orchestration_fallout_task"][0]["state"] == "open"
    assert dsql.tables.get("orchestration_outbox", []) == []


def test_vp_unavailable_fails_closed_503_on_reads(
    as_caller: Any, vp: Any, dsql: Any
) -> None:
    """VP outage → 503 ServiceUnavailable, never access (fail closed)."""
    seed_plan(dsql)
    vp.raises = TimeoutError("vp timeout")
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow"), None
    )
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["code"] == "503"
    assert body["reason"]


def test_vp_unavailable_fails_closed_503_on_commands(
    as_caller: Any, vp: Any, dsql: Any, moto_table: Any
) -> None:
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    seed_fallout_task(dsql)
    vp.raises = TimeoutError("vp timeout")
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert dsql.tables["orchestration_fallout_task"][0]["state"] == "open"


def test_authorized_caller_is_accepted(as_caller: Any, vp: Any, dsql: Any) -> None:
    """Spec scenario "Authorized caller is accepted": an order-operations
    caller reads the collection (200) and the Cedar decision used the right
    action."""
    seed_plan(dsql)
    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow"), None
    )
    assert result["statusCode"] == 200
    actions = {call["action"]["actionId"] for call in vp.calls}
    assert actions == {"viewOrchestrationData"}
