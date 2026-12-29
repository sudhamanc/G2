"""Unit tests for the command handlers (task 4.4).

Covers the spec scenarios: "Operator retries a fallout item", "Operator
skips a fallout item" (dependents become eligible), "Duplicate fallout
action returns the original result" (the IdempotencyGateway replay), "Action
on an unknown fallout task is rejected" (404 shape), "A hold freezes
progress", "A rejected command publishes nothing", and the
pre-send-check-is-not-the-guarantee leg (a control callback sent for an item
that has since crossed PONR is rejected by the execution — 3.2). Plus the
amendment/cancellation shared-handler legs (diff applied, dedupe, post-PONR
rejection, cancellation before any item starts / mid-flight / duplicate /
post-PONR-reported) and the auth gates.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from galaxy_common import db
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import commands, deps, domain, repository
from orchestration.hub_client import ResolutionOutcome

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


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


@pytest.fixture(autouse=True)
def _authorized(as_caller: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)


@pytest.fixture
def fallout_setup(dsql: Any) -> None:
    """A plan with one item in fallout (waiting execution, callback id set)
    and its open fallout task."""
    seed_plan(dsql)
    seed_item(
        dsql,
        state="fallout",
        callback_id="cb-1",
        attempt=1,
        last_error="poll timeout",
        ponr=True,
    )
    seed_fallout_task(dsql)


# ==========================================================================
# Operator retries a fallout item
# ==========================================================================


def test_operator_retries_a_fallout_item(
    dsql: Any, fallout_setup: Any, lambda_client: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "Operator retries a fallout item": the item re-runs from
    its failed step (the retry control callback on the waiting execution),
    the plan reflects the retry (attempt incremented, task resolved) and an
    event is published."""
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry", "comment": "Target recovered; retrying."},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "resolved"
    assert body["lastAction"] == "retry"

    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["state"] == "running"
    assert item["attempt"] == 2
    assert item["last_error"] is None

    # The retry control callback went to the waiting execution.
    assert len(lambda_client.callbacks) == 1
    assert lambda_client.callbacks[0]["CallbackId"] == "cb-1"
    payload = json.loads(lambda_client.callbacks[0]["Result"])
    assert payload == {"kind": "control", "command": "retry"}
    assert lambda_client.invokes == []

    # Exactly one PlanItemStateChangeEvent(running, previous fallout).
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == 1
    envelope = outbox_rows[0]["payload"]
    assert envelope["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
    assert envelope["subject"] == ITEM_ID
    assert envelope["data"]["event"]["planItem"]["state"] == "running"
    assert envelope["data"]["event"]["planItem"]["previousState"] == "fallout"
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert len(publisher.published) == 1


def test_retry_without_a_waiting_execution_reinvokes(
    dsql: Any, lambda_client: Any, moto_table: Any
) -> None:
    """The retry when the execution has ended: a coordinator re-invoke with
    the new attempt (fresh execution name), not a control callback."""
    seed_plan(dsql)
    seed_item(
        dsql, state="fallout", callback_id=None, attempt=2, execution_generation=1
    )
    seed_fallout_task(dsql)
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert lambda_client.callbacks == []
    assert len(lambda_client.invokes) == 1
    invoke = lambda_client.invokes[0]
    assert invoke["InvocationType"] == "Event"
    assert invoke["DurableExecutionName"] == f"{ITEM_ID}-g1-a3"
    payload = json.loads(invoke["Payload"])
    assert payload == {"planItemId": ITEM_ID, "executionGeneration": 1, "attempt": 3}


def test_retry_with_a_waiting_execution_keeps_the_execution_stamp(
    dsql: Any, lambda_client: Any, moto_table: Any
) -> None:
    """The retry when the execution is STILL WAITING (the item carries an
    active ``callback_id``): the retry routes through a control callback (the
    live execution self-heals the retry in place), NOT a re-invoke — and the
    execution stamp is KEPT.

    This is the complement of the LEG3 path (the execution ENDED → the stamp
    clears so the sweeper reconciles). Clearing the stamp here would leave a
    ``running`` item with a null ``execution_arn`` that the sweeper reads as an
    unconfirmed start and re-invokes as a SECOND named execution while the first
    is still live (see :func:`orchestration.repository.retry_item`)."""
    seed_plan(dsql)
    seed_item(
        dsql,
        state="fallout",
        callback_id="cb-1",
        attempt=2,
        execution_generation=1,
        execution_arn="arn:aws:lambda:us-east-2:123:function:live:live",
        execution_name=f"{ITEM_ID}-g1-a2",
    )
    seed_fallout_task(dsql)
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    # The retry routed through the control callback, not a re-invoke.
    assert lambda_client.invokes == []
    assert len(lambda_client.callbacks) == 1
    assert lambda_client.callbacks[0]["CallbackId"] == "cb-1"
    # The execution stamp is KEPT (the execution is alive and self-heals).
    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["state"] == "running"
    assert item["attempt"] == 3
    assert item["execution_arn"] == "arn:aws:lambda:us-east-2:123:function:live:live"
    assert item["execution_name"] == f"{ITEM_ID}-g1-a2"


def test_retry_reinvoke_degrades_when_the_router_lacks_the_arn(
    dsql: Any,
    lambda_client: Any,
    moto_table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-1244: the router's env does not set ``GALAXY_PLAN_ITEM_FUNCTION_ARN``
    (and its IAM lacks ``lambda:InvokeFunction`` on the plan-item alias). A
    fallout retry that reaches the re-invoke path (the execution ended — the
    item carries no active ``callback_id``) degrades to a **logged no-op**
    instead of a contained 500: the retry transaction has already committed
    (item → running, new attempt; task resolved; outbox) and the sweeper
    re-invokes the running-unconfirmed start — the retry is effectively
    applied."""
    # Simulate the router's env: the plan-item function ARN is absent.
    monkeypatch.delenv("GALAXY_PLAN_ITEM_FUNCTION_ARN", raising=False)
    seed_plan(dsql)
    seed_item(
        dsql, state="fallout", callback_id=None, attempt=2, execution_generation=1
    )
    seed_fallout_task(dsql)
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    # The retry is applied (200, not a contained 500): the transaction committed.
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "resolved"
    assert body["lastAction"] == "retry"
    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["state"] == "running"
    assert item["attempt"] == 3
    # The re-invoke degraded to a logged no-op (no invoke — the ARN is absent;
    # the sweeper reconciles the running-unconfirmed start).
    assert lambda_client.invokes == []
    assert lambda_client.callbacks == []


# ==========================================================================
# Operator skips a fallout item (dependents become eligible)
# ==========================================================================


def test_operator_skips_a_fallout_item(
    dsql: Any, fallout_setup: Any, moto_table: Any
) -> None:
    """Spec scenario "Operator skips a fallout item": the item is marked
    skipped and its dependents become eligible to start."""
    # A dependent pending item (depends on the fallout item).
    seed_item(
        dsql,
        item_id="dddddddd-0000-4000-8000-00000000000d",
        state="pending",
        depends_on=[ITEM_ID],
        step_id="start-billing",
    )
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "skip"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["lastAction"] == "skip"

    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["state"] == "skipped"

    # The dependents become eligible: the ready-item computation (the
    # coordinator's advance branch consumes the committed row) marks the
    # dependent ready — skip satisfies the dependency edge.
    items = db.transaction(
        lambda conn: repository.load_items_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    ready = domain.compute_ready_items(
        plan_state="active",
        items=[domain.ItemView.from_row(row) for row in items],
    )
    assert "dddddddd-0000-4000-8000-00000000000d" in ready

    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == 1
    envelope = outbox_rows[0]["payload"]
    assert envelope["data"]["event"]["planItem"]["state"] == "skipped"


# ==========================================================================
# Duplicate fallout action returns the original result (gateway replay)
# ==========================================================================


def test_duplicate_fallout_action_returns_the_original_result(
    dsql: Any, fallout_setup: Any, lambda_client: Any, moto_table: Any
) -> None:
    """Spec scenario "Duplicate fallout action returns the original result":
    the same ``Idempotency-Key`` replays the original result and the item is
    not restarted twice."""
    event = make_api_event(
        method="POST",
        path=f"{BASE}/falloutTask/{TASK_ID}/actions",
        headers={"Idempotency-Key": "key-1"},
        body={"action": "retry"},
    )
    first = commands.act_on_fallout_task_handler(event, None)
    assert first["statusCode"] == 200
    second = commands.act_on_fallout_task_handler(event, None)
    assert second["statusCode"] == 200
    assert json.loads(second["body"]) == json.loads(first["body"])

    # The item was restarted exactly once.
    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["attempt"] == 2
    assert len(lambda_client.callbacks) == 1


def test_missing_idempotency_key_is_400(
    dsql: Any, fallout_setup: Any, moto_table: Any
) -> None:
    """Every command requires ``Idempotency-Key`` (400 MissingIdempotencyKey)."""
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "MissingIdempotencyKey"


# ==========================================================================
# Action on an unknown fallout task is rejected (404 shape)
# ==========================================================================


def test_action_on_unknown_fallout_task_is_404(dsql: Any, moto_table: Any) -> None:
    """Spec scenario: a 404 with a TMF-shaped body whose ``code`` and
    ``reason`` are non-empty."""
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/00000000-0000-4000-8000-0000000000ff/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert "00000000-0000-4000-8000-0000000000ff" in body["message"]


def test_action_on_a_resolved_task_is_409(
    dsql: Any, fallout_setup: Any, moto_table: Any
) -> None:
    seed_fallout_task(
        dsql, task_id="e4e5f6a7-0000-4000-8000-00000000000e", state="resolved"
    )
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/e4e5f6a7-0000-4000-8000-00000000000e/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 409


# ==========================================================================
# Compensate / cancel — pre-PONR only
# ==========================================================================


def test_compensate_past_ponr_is_rejected(
    dsql: Any, fallout_setup: Any, moto_table: Any
) -> None:
    """The saga runs before the point of no return only."""
    # The seeded item is PONR-flagged and in fallout → at/past PONR.
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "compensate"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert "point of no return" in _body(result)["message"]


def test_compensate_pre_ponr_sends_the_control_callback(
    dsql: Any, fallout_setup: Any, lambda_client: Any, moto_table: Any
) -> None:
    # A pre-PONR item (ponr flag False, no past_ponr, no PONR ancestor).
    dsql.tables["orchestration_plan_item"][0]["ponr"] = False
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "compensate"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert len(lambda_client.callbacks) == 1
    payload = json.loads(lambda_client.callbacks[0]["Result"])
    assert payload == {"kind": "control", "command": "compensate"}
    task = db.transaction(
        lambda conn: repository.load_fallout_task(conn, TASK_ID),
        provider=deps.get_provider(),
    )
    assert task is not None
    assert task["state"] == "resolved"
    assert task["last_action"] == "compensate"


# ==========================================================================
# A hold freezes progress
# ==========================================================================


def test_a_hold_freezes_progress(dsql: Any, moto_table: Any) -> None:
    """Spec scenario "A hold freezes progress": the plan moves to ``hold``
    and the ready-item computation returns nothing while the hold is in
    place (an item completing during the hold does not start its
    dependents); unhold releases it."""
    seed_plan(dsql)
    seed_item(dsql, state="pending", step_id="a", depends_on=[])
    seed_item(
        dsql,
        item_id="bbbbbbbb-0000-4000-8000-00000000000b",
        state="pending",
        step_id="b",
        depends_on=[ITEM_ID],
    )

    held = commands.hold_process_flow_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/hold",
            headers={"Idempotency-Key": "hold-1"},
        ),
        None,
    )
    assert held["statusCode"] == 200
    assert _body(held)["state"] == "hold"

    items = db.transaction(
        lambda conn: repository.load_items_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    views = [domain.ItemView.from_row(row) for row in items]
    # Frozen: no item is ready while the plan is held.
    assert domain.compute_ready_items(plan_state="hold", items=views) == []

    # Exactly one OrchestrationPlanStateChangeEvent(active → hold).
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == 1
    envelope = outbox_rows[0]["payload"]
    assert envelope["type"] == "galaxy.orchestration.OrchestrationPlanStateChangeEvent"
    assert envelope["data"]["event"]["orchestrationPlan"]["state"] == "hold"
    assert envelope["data"]["event"]["orchestrationPlan"]["previousState"] == "active"

    unheld = commands.unhold_process_flow_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/unhold",
            headers={"Idempotency-Key": "unhold-1"},
        ),
        None,
    )
    assert unheld["statusCode"] == 200
    assert _body(unheld)["state"] == "active"
    assert domain.compute_ready_items(plan_state="active", items=views) == [ITEM_ID]


def test_hold_state_guards(dsql: Any, moto_table: Any) -> None:
    """Hold is accepted only from ``active``; unhold only from ``hold``."""
    seed_plan(dsql, state="completed")
    held = commands.hold_process_flow_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/hold",
            headers={"Idempotency-Key": "hold-1"},
        ),
        None,
    )
    assert held["statusCode"] == 409

    seed_plan(dsql, plan_id="f1e2d3c4-0000-4000-8000-000000000009", state="active")
    unheld = commands.unhold_process_flow_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/f1e2d3c4-0000-4000-8000-000000000009/unhold",
            headers={"Idempotency-Key": "unhold-1"},
        ),
        None,
    )
    assert unheld["statusCode"] == 409


# ==========================================================================
# Amendment — shared handler legs
# ==========================================================================


@pytest.fixture
def amendment_setup(dsql: Any, upstream: Any, catalog: Any) -> None:
    """A running plan with one item built from soi-1 (fingerprint F1) and a
    post-revision service order that adds soi-2."""
    seed_plan(dsql)
    seed_item(
        dsql,
        state="waiting",
        step_id="design-connectivity",
        input_fingerprint=plan_fingerprint(service_order_item(spec_id=SPEC_ID)),
    )
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID),
            service_order_item(item_id="soi-2", spec_id=SPEC_ID),
        ]
    )


def plan_fingerprint(soi: dict[str, Any]) -> str:
    from orchestration import plan_builder

    return plan_builder.input_fingerprint(soi)


def test_amendment_added_items_are_applied(
    dsql: Any, amendment_setup: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "Revision adds a site" (the added-item leg): new items
    are added as pending with their dependencies, existing items are
    untouched, and the plan generation is incremented."""
    result = commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["generation"] == 2
    assert body["lastAppliedRevisionRef"] == "rev-2"

    plan = db.transaction(
        lambda conn: repository.load_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert plan is not None
    assert plan["generation"] == 2
    assert plan["last_applied_revision_ref"] == "rev-2"

    items = db.transaction(
        lambda conn: repository.load_items_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    # The existing item is untouched; the new SOI's three steps are pending.
    assert len(items) == 4
    new_items = [item for item in items if item["service_order_item_id"] == "soi-2"]
    assert len(new_items) == 3
    assert all(item["state"] == "pending" for item in new_items)
    assert all(item["pattern_version"] == 1 for item in new_items)

    # The auditable revision row (outcome applied) + one plan event.
    revisions = db.transaction(
        lambda conn: repository.load_revisions_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert len(revisions) == 1
    assert revisions[0]["outcome"] == "applied"
    assert revisions[0]["revision_ref"] == "rev-2"
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == 1
    assert (
        outbox_rows[0]["payload"]["type"]
        == "galaxy.orchestration.OrchestrationPlanStateChangeEvent"
    )


def test_amendment_duplicate_revision_changes_nothing(
    dsql: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "Duplicate revision notification changes nothing" (the
    sync entry after the async branch): the ref was already applied — the
    original result, the plan is not diffed twice."""
    seed_plan(dsql, last_applied_revision_ref="rev-2", generation=2)
    result = commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["generation"] == 2
    # No new revision row, no new event.
    revisions = db.transaction(
        lambda conn: repository.load_revisions_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert revisions == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


def test_amendment_rejected_past_ponr_publishes_nothing(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "A rejected command publishes nothing" + "Post-PONR
    change is realized or rejected": the changed item is past PONR — the
    amendment is rejected with the TMF-shaped report naming the item; no
    event is published (the auditable rejection report is stored)."""
    seed_plan(dsql)
    seed_item(
        dsql,
        state="waiting",
        step_id="activate-security",
        ponr=True,
        past_ponr=True,
        input_fingerprint="stale-fingerprint",
    )
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    # The post-revision service order CHANGES the item's characteristics
    # (fingerprint mismatch → a changed entry past PONR).
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID, characteristics={"bandwidthMbps": 900})
        ]
    )
    result = commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["code"] == "409"
    assert body["reason"] == "AmendmentRejectedPastPONR"
    assert ITEM_ID in body["message"]

    # Nothing published; the plan is unchanged (generation, ref).
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    plan = db.transaction(
        lambda conn: repository.load_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert plan is not None
    assert plan["generation"] == 1
    assert plan["last_applied_revision_ref"] is None
    # The auditable rejection report is stored.
    revisions = db.transaction(
        lambda conn: repository.load_revisions_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert len(revisions) == 1
    assert revisions[0]["outcome"] == "rejected"
    assert revisions[0]["rejection_report"]["reason"] == "AmendmentRejectedPastPONR"


def test_amendment_unknown_plan_is_404(dsql: Any, moto_table: Any) -> None:
    result = commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/00000000-0000-4000-8000-0000000000ff/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    assert result["statusCode"] == 404


def test_amendment_on_a_cancelled_plan_is_409(
    dsql: Any, amendment_setup: Any, moto_table: Any
) -> None:
    dsql.tables["orchestration_plan"][0]["state"] = "cancelled"
    result = commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": "amend-1"},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )
    assert result["statusCode"] == 409


# ==========================================================================
# Cancellation — shared handler legs
# ==========================================================================


def test_cancellation_before_any_item_starts(
    dsql: Any, publisher: Any, lambda_client: Any, moto_table: Any
) -> None:
    """Spec scenario "Cancellation before any item starts": every item is
    cancelled, no execution is started, and the plan shows cancelled."""
    seed_plan(dsql)
    seed_item(dsql, item_id="11111111-0000-4000-8000-000000000001", state="pending")
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        state="pending",
        depends_on=["11111111-0000-4000-8000-000000000001"],
    )
    result = commands.submit_cancellation_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/cancellation",
            headers={"Idempotency-Key": "cancel-1"},
            body={"cancellationRef": "cancel-req-1"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "cancelled"
    assert body["cancellationRef"] == "cancel-req-1"

    items = db.transaction(
        lambda conn: repository.load_items_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert all(item["state"] == "cancelled" for item in items)
    # No execution started: no control callback, no invoke.
    assert lambda_client.callbacks == []
    assert lambda_client.invokes == []
    # Events: plan (active→cancelling), plan (cancelling→cancelled) + one
    # item event per cancelled item.
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == 4
    types = [row["payload"]["type"] for row in outbox_rows]
    assert types.count("galaxy.orchestration.OrchestrationPlanStateChangeEvent") == 2
    assert types.count("galaxy.orchestration.PlanItemStateChangeEvent") == 2


def test_cancellation_mid_flight(
    dsql: Any, lambda_client: Any, moto_table: Any
) -> None:
    """Spec scenario "Cancellation mid-flight": the running pre-PONR item
    receives a cancel control callback, pending items are cancelled, and the
    plan reflects the cancellation (``cancelling`` — not every item is
    terminal yet)."""
    seed_plan(dsql)
    seed_item(
        dsql,
        state="running",
        callback_id="cb-run",
        ponr=False,
        step_id="design-connectivity",
    )
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        state="pending",
        depends_on=[ITEM_ID],
    )
    result = commands.submit_cancellation_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/cancellation",
            headers={"Idempotency-Key": "cancel-1"},
            body={"cancellationRef": "cancel-req-1"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "cancelling"

    # The running pre-PONR item got the cancel control callback.
    assert len(lambda_client.callbacks) == 1
    assert lambda_client.callbacks[0]["CallbackId"] == "cb-run"
    payload = json.loads(lambda_client.callbacks[0]["Result"])
    assert payload == {"kind": "control", "command": "cancel"}
    # The running item is NOT cancelled in place (the execution runs the
    # saga); the pending item is.
    running = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    pending = db.transaction(
        lambda conn: repository.load_item(conn, "22222222-0000-4000-8000-000000000002"),
        provider=deps.get_provider(),
    )
    assert running is not None and running["state"] == "running"
    assert pending is not None and pending["state"] == "cancelled"


def test_duplicate_cancellation_changes_nothing(
    dsql: Any, publisher: Any, lambda_client: Any, moto_table: Any
) -> None:
    """Spec scenario "Duplicate cancellation changes nothing": the same
    cancellation ref re-enters idempotently — nothing changes, nothing is
    published."""
    seed_plan(dsql, state="cancelling", cancellation_ref="cancel-req-1")
    seed_item(dsql, state="cancelled")
    before_outbox = len(dsql.tables.get("orchestration_outbox", []))
    result = commands.submit_cancellation_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/cancellation",
            headers={"Idempotency-Key": "cancel-1"},
            body={"cancellationRef": "cancel-req-1"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "cancelling"
    assert len(dsql.tables.get("orchestration_outbox", [])) == before_outbox
    assert publisher.published == []
    assert lambda_client.callbacks == []


def test_cancellation_post_ponr_item_is_reported_not_cancelled(
    dsql: Any, lambda_client: Any, moto_table: Any
) -> None:
    """Spec scenario "Post-PONR cancellation is reported, not silently
    dropped": the post-PONR running item is NOT cancelled in place (it is
    reported upstream by the coordinator — workMustStop + PONR facts); the
    pending item is cancelled."""
    seed_plan(dsql)
    seed_item(dsql, state="running", callback_id="cb-post", ponr=True, past_ponr=True)
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        state="pending",
        depends_on=[ITEM_ID],
    )
    result = commands.submit_cancellation_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/cancellation",
            headers={"Idempotency-Key": "cancel-1"},
            body={"cancellationRef": "cancel-req-1"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    # The post-PONR item received NO cancel control callback.
    assert lambda_client.callbacks == []
    post = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert post is not None
    assert post["state"] == "running"  # not cancelled in place
    pending = db.transaction(
        lambda conn: repository.load_item(conn, "22222222-0000-4000-8000-000000000002"),
        provider=deps.get_provider(),
    )
    assert pending is not None and pending["state"] == "cancelled"


def test_cancellation_on_a_cancelled_plan_with_a_different_ref_is_409(
    dsql: Any, moto_table: Any
) -> None:
    seed_plan(dsql, state="cancelled", cancellation_ref="cancel-req-1")
    result = commands.submit_cancellation_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/cancellation",
            headers={"Idempotency-Key": "cancel-1"},
            body={"cancellationRef": "cancel-req-2"},
        ),
        None,
    )
    assert result["statusCode"] == 409


# ==========================================================================
# The pre-send check is not the guarantee (TM-ORCH-02)
# ==========================================================================


def test_pre_send_check_is_not_the_guarantee(dsql: Any) -> None:
    """A control callback sent for an item that has since crossed PONR is
    rejected by the execution: the coordinator's pre-send check passed (the
    item was pre-PONR when the cancel was sent), but between the send and
    the callback landing the item completed and crossed PONR — the
    execution's own re-validation (the 3.2 rule table) rejects it with a
    no-op + audit, never a state change."""
    # The item was pre-PONR when the cancellation was processed: the cancel
    # control callback was sent (the pre-send check is an optimization).
    decision_before = domain.validate_control(
        "cancel", domain.WAIT_FOR_COMPLETION, "pre", terminal=False
    )
    assert decision_before.accepted is True

    # …the item completes and crosses PONR before the callback lands.
    decision_after = domain.validate_control(
        "cancel", domain.WAIT_FOR_COMPLETION, "past", terminal=False
    )
    assert decision_after.accepted is False
    assert decision_after.reason == domain.REASON_PAST_PONR

    # The rejection is a no-op + audit, never a state change: the item keeps
    # waiting (the caller re-enters the same wait with a fresh callback id).
    assert decision_after.reason == "past-ponr"


# ==========================================================================
# Plan-building trigger (the sync entry)
# ==========================================================================


def test_plan_building_trigger_builds_the_plan(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )
    result = commands.trigger_plan_building_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/planBuildingTrigger",
            headers={"Idempotency-Key": "trigger-1"},
            body={"serviceOrderId": SERVICE_ORDER_ID},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["@type"] == "ProcessFlow"
    assert body["serviceOrderId"] == SERVICE_ORDER_ID
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["state"] == "active"
    assert len(dsql.tables.get("orchestration_plan", [])) == 1


def test_plan_building_trigger_duplicate_returns_the_original(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "Synchronous trigger returns the original result": the
    second trigger (different Idempotency-Key — the gateway does not replay)
    returns the original plan; no second plan, no second event."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )
    first = commands.trigger_plan_building_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/planBuildingTrigger",
            headers={"Idempotency-Key": "trigger-1"},
            body={"serviceOrderId": SERVICE_ORDER_ID},
        ),
        None,
    )
    assert first["statusCode"] == 200
    dsql.violate_unique("INSERT INTO orchestration_plan")
    second = commands.trigger_plan_building_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/planBuildingTrigger",
            headers={"Idempotency-Key": "trigger-2"},
            body={"serviceOrderId": SERVICE_ORDER_ID},
        ),
        None,
    )
    assert second["statusCode"] == 200
    assert json.loads(second["body"])["id"] == json.loads(first["body"])["id"]
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert len(dsql.tables.get("orchestration_outbox", [])) == 1
    assert len(publisher.published) == 1


def test_closed_command_payload_rejects_unknown_fields(
    dsql: Any, moto_table: Any
) -> None:
    """TM-ORCH-08: the command payloads are closed — a mass-assignment key
    is a 400 naming the key."""
    result = commands.trigger_plan_building_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/planBuildingTrigger",
            headers={"Idempotency-Key": "trigger-1"},
            body={"serviceOrderId": SERVICE_ORDER_ID, "state": "cancelled"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "state" in _body(result)["message"]


# ==========================================================================
# The command gate (D14, m-1129) — commands are gated by orchestrationCommand
# ==========================================================================


def test_customer_project_manager_is_denied_commands(
    dsql: Any, as_caller: Any, vp: Any, fallout_setup: Any, moto_table: Any
) -> None:
    """Spec scenario "Caller without orchestration authorization is
    forbidden": a customerProjectManager-role caller gets 403 TMF-shaped on
    commands and the plan is unchanged."""
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    result = commands.act_on_fallout_task_handler(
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
    # The plan is unchanged: the task is still open, the item still fallout.
    task = db.transaction(
        lambda conn: repository.load_fallout_task(conn, TASK_ID),
        provider=deps.get_provider(),
    )
    assert task is not None and task["state"] == "open"
    assert dsql.tables.get("orchestration_outbox", []) == []


def test_vp_unavailable_fails_closed_503_on_commands(
    dsql: Any, as_caller: Any, vp: Any, fallout_setup: Any, moto_table: Any
) -> None:
    vp.raises = TimeoutError("vp timeout")
    as_caller(ORDER_OPERATIONS)
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["code"] == "503"
    # Fail closed: no state change.
    task = db.transaction(
        lambda conn: repository.load_fallout_task(conn, TASK_ID),
        provider=deps.get_provider(),
    )
    assert task is not None and task["state"] == "open"


def test_missing_token_is_401_on_commands(
    dsql: Any, monkeypatch: pytest.MonkeyPatch, fallout_setup: Any, moto_table: Any
) -> None:
    def raise_401(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_401)
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "retry"},
        ),
        None,
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"]
    assert body["reason"]
    # No state change: no plan was created, no task resolved.
    task = db.transaction(
        lambda conn: repository.load_fallout_task(conn, TASK_ID),
        provider=deps.get_provider(),
    )
    assert task is not None and task["state"] == "open"


# ==========================================================================
# Amendment-add capability resolution (task 3.4)
# ==========================================================================

CAP_AMEND = "provisionDevice"
CAP_AMEND_ADAPTER = "2b3c4d5e-0000-4000-8000-000000000012"
CAP_AMEND_RULE = "3c4d5e6f-0000-4000-8000-000000000013"
CAP_AMEND_SYSTEM = "acme-fulfillment"
CAP_AMEND_OPERATION = "provisionDevice"
AMENDMENT_INSTANT = datetime(2027, 1, 2, 0, 0, 0, 123456, tzinfo=UTC)
AMENDMENT_INSTANT_TEXT = "2027-01-02T00:00:00.123456Z"
OLD_PINNED_AT = "2026-12-15T00:00:00+00:00"
CONTEXT = {
    "customerId": "cust-1",
    "productSpecificationId": "ps-sdwan-100",
    "region": "US",
    "vendor": "ACME",
}


def _capability_steps(capability: str = CAP_AMEND) -> list[dict[str, Any]]:
    """A published pattern with one capability-target call step."""
    return [
        {
            "id": "provision",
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
            "ponr": False,
        }
    ]


def _capability_soi(
    *,
    item_id: str = "soi-2",
    vendor: str = "ACME",
    country: str = "US",
    product_order_item_id: str = "poi-1",
) -> dict[str, Any]:
    soi = service_order_item(
        item_id=item_id,
        spec_id=SPEC_ID,
        characteristics={"country": country, "vendor": vendor},
    )
    soi["productOrderItemId"] = product_order_item_id
    return soi


def _capability_product_order() -> dict[str, Any]:
    return {
        "id": PRODUCT_ORDER_ID,
        "productOrderItem": [
            {
                "id": "poi-1",
                "product": {"productSpecification": {"id": "ps-sdwan-100"}},
            }
        ],
    }


def _automated_outcome(
    capability: str,
    instant: str,
    *,
    adapter_id: str = CAP_AMEND_ADAPTER,
    routing_rule_id: str = CAP_AMEND_RULE,
    system_id: str = CAP_AMEND_SYSTEM,
    operation: str = CAP_AMEND_OPERATION,
    completion_mode: str | None = "callback",
) -> ResolutionOutcome:
    return ResolutionOutcome(
        capability=capability,
        instant=instant,
        resolved_at=instant,
        adapter_kind="automated",
        adapter_id=adapter_id,
        routing_rule_id=routing_rule_id,
        routing_rule_version=1,
        system_id=system_id,
        operation=operation,
        completion_mode=completion_mode,
    )


class _FakeCapabilityHub:
    """The resolution seam fake: records calls and returns a scripted
    outcome per capability (a ``ResolutionOutcome`` or a factory
    ``(context, instant) -> ResolutionOutcome``); unlisted capabilities fall
    back to manual; ``raises`` injects an error on every call."""

    def __init__(
        self,
        *,
        outcomes: dict[str, Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.outcomes: dict[str, Any] = outcomes or {}
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def resolve_capability(
        self, *, capability: str, context: dict[str, str], instant: str
    ) -> ResolutionOutcome:
        self.calls.append(
            {"capability": capability, "context": dict(context), "instant": instant}
        )
        if self.raises is not None:
            raise self.raises
        scripted = self.outcomes.get(capability)
        if scripted is None:
            return ResolutionOutcome(
                capability=capability,
                instant=instant,
                resolved_at=instant,
                adapter_kind="manual",
            )
        if isinstance(scripted, ResolutionOutcome):
            return scripted
        return scripted(context, instant)


@pytest.fixture
def capability_hub() -> _FakeCapabilityHub:
    hub = _FakeCapabilityHub()
    deps.set_hub_client(hub)
    return hub


@pytest.fixture
def amendment_clock(monkeypatch: pytest.MonkeyPatch) -> type[datetime]:
    """Freeze ``commands.datetime`` at the amendment instant (one capture per
    amendment batch)."""

    class FixedClock(datetime):
        now_calls = 0

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            cls.now_calls += 1
            return AMENDMENT_INSTANT

    monkeypatch.setattr(commands, "datetime", FixedClock, raising=False)
    return FixedClock


def _seed_pinned_existing_item(
    dsql: Any,
    *,
    input_fingerprint: str | None = None,
    adapter_kind: str = "manual",
) -> dict[str, Any]:
    """Seed the plan's existing soi-1 item with pinned manual routing
    (created earlier) so the amendment must never re-resolve it."""
    seed_item(
        dsql,
        state="waiting",
        step_id="provision",
        input_fingerprint=(
            input_fingerprint
            if input_fingerprint is not None
            else plan_fingerprint(service_order_item(spec_id=SPEC_ID))
        ),
    )
    row = dsql.tables["orchestration_plan_item"][0]
    row.update(
        {
            "capability_name": CAP_AMEND,
            "adapter_kind": adapter_kind,
            "adapter_id": None,
            "routing_rule_id": None,
            "resolved_system_id": None,
            "resolved_operation": None,
            "resolved_completion_mode": None,
            "resolved_at": OLD_PINNED_AT,
            "manual_task_id": None,
            "completion_data": None,
        }
    )
    return row


@pytest.fixture
def capability_amendment_setup(
    dsql: Any, upstream: Any, catalog: Any, product_ordering: Any
) -> dict[str, Any]:
    """A running plan with soi-1 pinned to manual routing and a post-revision
    service order that adds soi-2 (a capability-target item)."""
    seed_plan(dsql)
    existing = _seed_pinned_existing_item(dsql)
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_capability_steps()
    )
    order = service_order(
        items=[service_order_item(spec_id=SPEC_ID), _capability_soi()],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = _capability_product_order()
    return existing


def _amend(commands_module_key: str) -> dict[str, Any]:
    return commands.submit_amendment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/amendment",
            headers={"Idempotency-Key": commands_module_key},
            body={"revisionRef": "rev-2"},
        ),
        None,
    )


def _load_items() -> list[dict[str, Any]]:
    return db.transaction(
        lambda conn: repository.load_items_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )


def test_amendment_added_capability_item_resolves_at_amendment_instant(
    dsql: Any,
    capability_amendment_setup: dict[str, Any],
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    amendment_clock: type[datetime],
    publisher: Any,
    moto_table: Any,
) -> None:
    """Spec scenario "An amendment-added item resolves with the routing
    effective at addition": the added item resolves once at one amendment
    instant; the existing item keeps its pinned manual routing and the plan
    generation increments."""
    capability_hub.outcomes[CAP_AMEND] = lambda ctx, instant: _automated_outcome(
        CAP_AMEND, instant
    )
    result = _amend("amend-cap-1")
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["generation"] == 2
    assert body["lastAppliedRevisionRef"] == "rev-2"

    # One amendment instant; one product-order read; one resolution call.
    assert amendment_clock.now_calls == 1
    assert product_ordering.calls == [PRODUCT_ORDER_ID]
    assert len(capability_hub.calls) == 1
    call = capability_hub.calls[0]
    assert call["capability"] == CAP_AMEND
    assert call["context"] == CONTEXT
    assert call["instant"] == AMENDMENT_INSTANT_TEXT

    plan = db.transaction(
        lambda conn: repository.load_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert plan is not None
    assert plan["generation"] == 2
    assert plan["last_applied_revision_ref"] == "rev-2"

    items = _load_items()
    assert len(items) == 2
    by_soi = {item["service_order_item_id"]: item for item in items}
    existing = by_soi["soi-1"]
    assert existing["id"] == ITEM_ID
    assert existing["state"] == "waiting"
    assert existing["capability_name"] == CAP_AMEND
    assert existing["adapter_kind"] == "manual"
    assert existing["adapter_id"] is None
    assert existing["routing_rule_id"] is None
    assert existing["resolved_system_id"] is None
    assert existing["resolved_operation"] is None
    assert existing["resolved_completion_mode"] is None
    assert existing["resolved_at"] == OLD_PINNED_AT

    added = by_soi["soi-2"]
    assert added["state"] == "pending"
    assert added["capability_name"] == CAP_AMEND
    assert added["adapter_kind"] == "automated"
    assert added["adapter_id"] == CAP_AMEND_ADAPTER
    assert added["routing_rule_id"] == CAP_AMEND_RULE
    assert added["resolved_system_id"] == CAP_AMEND_SYSTEM
    assert added["resolved_operation"] == CAP_AMEND_OPERATION
    assert added["resolved_completion_mode"] == "callback"
    assert added["resolved_at"] == AMENDMENT_INSTANT.isoformat()

    revisions = db.transaction(
        lambda conn: repository.load_revisions_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert len(revisions) == 1
    assert revisions[0]["outcome"] == "applied"
    assert len(dsql.tables.get("orchestration_outbox", [])) == 1
    assert len(publisher.published) == 1


def test_amendment_added_items_dedupe_resolution_by_capability_and_context(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    amendment_clock: type[datetime],
    moto_table: Any,
) -> None:
    """Added items sharing ``(capability, context)`` call the hub once and
    are pinned from the same outcome at the same amendment instant."""
    seed_plan(dsql)
    _seed_pinned_existing_item(dsql)
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_capability_steps()
    )
    order = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID),
            _capability_soi(item_id="soi-2"),
            _capability_soi(item_id="soi-3"),
        ],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = _capability_product_order()
    capability_hub.outcomes[CAP_AMEND] = lambda ctx, instant: _automated_outcome(
        CAP_AMEND, instant
    )

    result = _amend("amend-cap-dedupe")
    assert result["statusCode"] == 200

    assert len(capability_hub.calls) == 1
    assert capability_hub.calls[0]["context"] == CONTEXT
    assert product_ordering.calls == [PRODUCT_ORDER_ID]

    items = _load_items()
    added = [
        item for item in items if item["service_order_item_id"] in {"soi-2", "soi-3"}
    ]
    assert len(added) == 2
    for item in added:
        assert item["capability_name"] == CAP_AMEND
        assert item["adapter_kind"] == "automated"
        assert item["adapter_id"] == CAP_AMEND_ADAPTER
        assert item["routing_rule_id"] == CAP_AMEND_RULE
        assert item["resolved_system_id"] == CAP_AMEND_SYSTEM
        assert item["resolved_operation"] == CAP_AMEND_OPERATION
        assert item["resolved_completion_mode"] == "callback"
        assert item["resolved_at"] == AMENDMENT_INSTANT.isoformat()


def test_amendment_added_capability_with_no_route_pins_manual_kind(
    dsql: Any,
    capability_amendment_setup: dict[str, Any],
    capability_hub: _FakeCapabilityHub,
    amendment_clock: type[datetime],
    moto_table: Any,
) -> None:
    """An added capability whose resolution falls back to manual pins
    ``adapter_kind`` manual with the ids NULL and the resolution instant."""
    result = _amend("amend-cap-manual")
    assert result["statusCode"] == 200
    assert len(capability_hub.calls) == 1
    assert capability_hub.calls[0]["capability"] == CAP_AMEND

    added = next(
        item for item in _load_items() if item["service_order_item_id"] == "soi-2"
    )
    assert added["capability_name"] == CAP_AMEND
    assert added["adapter_kind"] == "manual"
    assert added["adapter_id"] is None
    assert added["routing_rule_id"] is None
    assert added["resolved_system_id"] is None
    assert added["resolved_operation"] is None
    assert added["resolved_completion_mode"] is None
    assert added["resolved_at"] == AMENDMENT_INSTANT.isoformat()


def test_amendment_amended_in_place_item_keeps_routing_and_is_not_resolved(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    amendment_clock: type[datetime],
    lambda_client: Any,
    moto_table: Any,
) -> None:
    """A pre-PONR changed item (amended in place) keeps its pinned routing
    and is not re-resolved; only the added item resolves."""
    seed_plan(dsql)
    seed_item(
        dsql,
        state="running",
        step_id="provision",
        callback_id="cb-1",
        ponr=False,
        input_fingerprint="stale-fingerprint",
    )
    row = dsql.tables["orchestration_plan_item"][0]
    row.update(
        {
            "capability_name": CAP_AMEND,
            "adapter_kind": "manual",
            "adapter_id": None,
            "routing_rule_id": None,
            "resolved_system_id": None,
            "resolved_operation": None,
            "resolved_completion_mode": None,
            "resolved_at": OLD_PINNED_AT,
        }
    )
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_capability_steps()
    )
    order = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID, characteristics={"bandwidthMbps": 900}),
            _capability_soi(),
        ],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = _capability_product_order()
    capability_hub.outcomes[CAP_AMEND] = lambda ctx, instant: _automated_outcome(
        CAP_AMEND, instant
    )

    result = _amend("amend-cap-inplace")
    assert result["statusCode"] == 200
    assert _body(result)["generation"] == 2

    # Resolution ran once, for the added item only.
    assert len(capability_hub.calls) == 1
    items = _load_items()
    by_soi = {item["service_order_item_id"]: item for item in items}
    existing = by_soi["soi-1"]
    assert existing["id"] == ITEM_ID
    assert existing["state"] == "running"
    assert existing["capability_name"] == CAP_AMEND
    assert existing["adapter_kind"] == "manual"
    assert existing["adapter_id"] is None
    assert existing["resolved_at"] == OLD_PINNED_AT

    added = by_soi["soi-2"]
    assert added["adapter_kind"] == "automated"
    assert added["adapter_id"] == CAP_AMEND_ADAPTER
    assert added["resolved_at"] == AMENDMENT_INSTANT.isoformat()

    # The pre-PONR changed item received the amend control callback.
    assert len(lambda_client.callbacks) == 1
    assert lambda_client.callbacks[0]["CallbackId"] == "cb-1"
    assert json.loads(lambda_client.callbacks[0]["Result"]) == {
        "kind": "control",
        "command": "amend",
    }


def test_amendment_duplicate_revision_is_idempotent_with_no_second_resolution(
    dsql: Any,
    capability_amendment_setup: dict[str, Any],
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    amendment_clock: type[datetime],
    publisher: Any,
    moto_table: Any,
) -> None:
    """Spec scenario "Duplicate revision notification changes nothing": the
    second amendment call with the same ref returns the original result with
    no second resolution, no new items, revision or event."""
    capability_hub.outcomes[CAP_AMEND] = lambda ctx, instant: _automated_outcome(
        CAP_AMEND, instant
    )
    first = _amend("amend-cap-dup-1")
    assert first["statusCode"] == 200
    assert len(capability_hub.calls) == 1
    assert len(_load_items()) == 2

    second = _amend("amend-cap-dup-2")
    assert second["statusCode"] == 200
    assert _body(second)["generation"] == 2
    assert _body(second)["lastAppliedRevisionRef"] == "rev-2"
    assert len(capability_hub.calls) == 1
    assert product_ordering.calls == [PRODUCT_ORDER_ID]
    assert amendment_clock.now_calls == 1
    assert len(_load_items()) == 2
    revisions = db.transaction(
        lambda conn: repository.load_revisions_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert len(revisions) == 1
    assert len(dsql.tables.get("orchestration_outbox", [])) == 1
    assert len(publisher.published) == 1


def test_amendment_seeded_applied_ref_skips_resolution(
    dsql: Any,
    capability_amendment_setup: dict[str, Any],
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    amendment_clock: type[datetime],
    publisher: Any,
    moto_table: Any,
) -> None:
    """A revision ref already applied (the sync entry after the async branch)
    returns the original plan with zero hub/product-order reads."""
    dsql.tables["orchestration_plan"][0].update(
        {"last_applied_revision_ref": "rev-2", "generation": 2}
    )
    result = _amend("amend-cap-already")
    assert result["statusCode"] == 200
    assert _body(result)["generation"] == 2
    assert capability_hub.calls == []
    assert product_ordering.calls == []
    assert amendment_clock.now_calls == 0
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


def test_amendment_past_ponr_rejection_keeps_pinned_routing_and_skips_resolution(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    publisher: Any,
    moto_table: Any,
) -> None:
    """Spec scenario "A past-PONR change leaves the resolved routing
    unchanged": the amendment is rejected with a TMF-shaped error naming the
    item; the pinned routing is unchanged and no resolution runs for the
    added capability item."""
    seed_plan(dsql)
    seed_item(
        dsql,
        state="waiting",
        step_id="provision",
        ponr=True,
        past_ponr=True,
        input_fingerprint="stale-fingerprint",
    )
    row = dsql.tables["orchestration_plan_item"][0]
    row.update(
        {
            "capability_name": CAP_AMEND,
            "adapter_kind": "automated",
            "adapter_id": CAP_AMEND_ADAPTER,
            "routing_rule_id": CAP_AMEND_RULE,
            "resolved_system_id": CAP_AMEND_SYSTEM,
            "resolved_operation": CAP_AMEND_OPERATION,
            "resolved_completion_mode": "callback",
            "resolved_at": OLD_PINNED_AT,
        }
    )
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_capability_steps()
    )
    order = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID, characteristics={"bandwidthMbps": 900}),
            _capability_soi(),
        ],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = _capability_product_order()

    result = _amend("amend-cap-past-ponr")
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["code"] == "409"
    assert body["reason"] == "AmendmentRejectedPastPONR"
    assert ITEM_ID in body["message"]

    # Nothing resolved, nothing published, nothing added.
    assert capability_hub.calls == []
    assert product_ordering.calls == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    items = _load_items()
    assert len(items) == 1
    existing = items[0]
    assert existing["id"] == ITEM_ID
    assert existing["capability_name"] == CAP_AMEND
    assert existing["adapter_kind"] == "automated"
    assert existing["adapter_id"] == CAP_AMEND_ADAPTER
    assert existing["routing_rule_id"] == CAP_AMEND_RULE
    assert existing["resolved_system_id"] == CAP_AMEND_SYSTEM
    assert existing["resolved_operation"] == CAP_AMEND_OPERATION
    assert existing["resolved_completion_mode"] == "callback"
    assert existing["resolved_at"] == OLD_PINNED_AT
    plan = db.transaction(
        lambda conn: repository.load_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert plan is not None
    assert plan["generation"] == 1
    assert plan["last_applied_revision_ref"] is None


def test_amendment_unregistered_capability_is_400_and_changes_nothing(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    publisher: Any,
    moto_table: Any,
) -> None:
    """Hub resolution 404 (unregistered capability) maps to a TMF 400
    ``UnknownCapability`` naming the capability before the transaction: no
    plan change, no added item, no outbox row, nothing published."""
    seed_plan(dsql)
    _seed_pinned_existing_item(dsql)
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_capability_steps("teleportCustomer")
    )
    order = service_order(
        items=[service_order_item(spec_id=SPEC_ID), _capability_soi()],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = _capability_product_order()
    capability_hub.raises = TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="UnknownCapability",
        message=(
            "capability 'teleportCustomer' is not registered in the integration hub"
        ),
    )

    result = _amend("amend-cap-unknown")
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["code"] == "400"
    assert body["reason"] == "UnknownCapability"
    assert "teleportCustomer" in body["message"]

    assert len(capability_hub.calls) == 1
    assert capability_hub.calls[0]["capability"] == "teleportCustomer"
    assert product_ordering.calls == [PRODUCT_ORDER_ID]
    plan = db.transaction(
        lambda conn: repository.load_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert plan is not None
    assert plan["generation"] == 1
    assert plan["last_applied_revision_ref"] is None
    items = _load_items()
    assert len(items) == 1
    assert items[0]["adapter_kind"] == "manual"
    assert items[0]["resolved_at"] == OLD_PINNED_AT
    revisions = db.transaction(
        lambda conn: repository.load_revisions_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert revisions == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


def test_amendment_hub_outage_is_503_and_changes_nothing(
    dsql: Any,
    capability_amendment_setup: dict[str, Any],
    publisher: Any,
    capability_hub: _FakeCapabilityHub,
    moto_table: Any,
) -> None:
    """A hub outage/timeout during amendment-add resolution is transient:
    sync entry answers 503 ``DependencyUnavailable`` and nothing is stored or
    published."""
    capability_hub.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DependencyUnavailable",
        message="Integration hub resolution is unavailable; retry the trigger",
    )
    result = _amend("amend-cap-outage")
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["code"] == "503"
    assert body["reason"] == "DependencyUnavailable"
    assert len(capability_hub.calls) == 1
    plan = db.transaction(
        lambda conn: repository.load_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert plan is not None
    assert plan["generation"] == 1
    assert plan["last_applied_revision_ref"] is None
    assert len(_load_items()) == 1
    revisions = db.transaction(
        lambda conn: repository.load_revisions_for_plan(conn, PLAN_ID),
        provider=deps.get_provider(),
    )
    assert revisions == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


def test_amendment_fixed_system_addition_makes_no_resolution_call(
    dsql: Any,
    amendment_setup: Any,
    product_ordering: Any,
    capability_hub: _FakeCapabilityHub,
    publisher: Any,
    moto_table: Any,
) -> None:
    """Fixed-system additions keep the delivered behavior: no product-order
    read, no resolution call and all capability columns NULL."""
    result = _amend("amend-fixed")
    assert result["statusCode"] == 200
    assert capability_hub.calls == []
    assert product_ordering.calls == []
    items = _load_items()
    new_items = [item for item in items if item["service_order_item_id"] == "soi-2"]
    assert len(new_items) == 3
    for item in new_items:
        assert item["capability_name"] is None
        assert item["adapter_kind"] is None
        assert item["adapter_id"] is None
        assert item["routing_rule_id"] is None
        assert item["resolved_system_id"] is None
        assert item["resolved_operation"] is None
        assert item["resolved_completion_mode"] is None
        assert item["resolved_at"] is None
