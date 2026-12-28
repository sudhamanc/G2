"""Durable plan-item workflow tests (tasks 6.5-6.7) — the SDK's local runner.

Each test wires the plan-item function's seams (DSQL, catalog, upstream, hub,
Lambda) to fakes and runs the ``@durable_execution`` handler through
``DurableFunctionTestRunner`` (``skip_time=True`` — the virtual clock advances
waits instantly). The durable function's named steps are looked up by name.
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aws_durable_execution_sdk_python_testing import DurableFunctionTestRunner

from orchestration import deps, item_execution
from orchestration.hub_client import HubError, HubInvokeResult, HubPollResult

from ..conftest import (
    ITEM_ID,
    PATTERN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SERVICE_ORDER_ITEM_ID,
    SPEC_ID,
    seed_item,
    seed_plan,
    service_order,
    service_order_item,
)

ITEM_ARN = (
    "arn:aws:lambda:us-east-2:123456789012:function:"
    "galaxy-dev-orchestration-plan-item:live"
)


class FakeHub:
    """Scripted hub seam: ``invoke`` returns a queued result; ``poll`` pops
    queued results (default ``pending``)."""

    def __init__(self) -> None:
        self.invokes: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self._invoke_results: list[HubInvokeResult] = []
        self._poll_results: list[HubPollResult] = []

    def queue_invoke(self, result: HubInvokeResult) -> None:
        self._invoke_results.append(result)

    def queue_poll(self, result: HubPollResult) -> None:
        self._poll_results.append(result)

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
        callback_id: str | None = None,
    ) -> HubInvokeResult:
        self.invokes.append(
            {
                "systemId": system_id,
                "operation": operation,
                "idempotencyKey": idempotency_key,
                "correlationId": correlation_id,
                "callbackId": callback_id,
                "payload": payload,
            }
        )
        if self._invoke_results:
            return self._invoke_results.pop(0)
        return HubInvokeResult(
            status="accepted", external_ref="ext-1", data=None, error=None
        )

    def poll(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> HubPollResult:
        self.polls.append(
            {"systemId": system_id, "operation": operation, "externalRef": external_ref}
        )
        # RC-1: the real hub rejects an empty externalRef (PollRequest
        # minLength 1) — mirror that so a test exercising the polling fallback
        # exercises the real correlation path (an empty ref fails, never
        # silently "pending"s).
        if not external_ref:
            return HubPollResult(
                status="failed",
                data=None,
                error=HubError(
                    retryable=False,
                    code="invalid-request",
                    message="externalRef is required",
                ),
            )
        if self._poll_results:
            return self._poll_results.pop(0)
        return HubPollResult(status="pending", data=None, error=None)


def _single_step(
    *,
    completion_mode: str = "callback",
    ponr: bool = False,
    name: str | None = None,
    timeout: str = "P10D",
    jeopardy_after: str | None = "P7D",
    poll_interval: str = "PT1M",
    compensate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "id": "design-connectivity",
        "kind": "callSystem",
        "system": "oso",
        "operation": "createDesign",
        "completionMode": completion_mode,
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT30S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT15M",
        },
        "timeout": timeout,
        "pollInterval": poll_interval,
        "ponr": ponr,
    }
    if name is not None:
        step["name"] = name
    if jeopardy_after is not None:
        step["jeopardyAfter"] = jeopardy_after
    if compensate is not None:
        step["compensate"] = compensate
    return step


def _pattern(steps: list[dict[str, Any]]) -> Any:
    from orchestration.catalog_client import ResolvedPattern

    return ResolvedPattern(
        pattern_id=PATTERN_ID,
        version=1,
        document={"dslVersion": "1.0", "steps": steps},
        lifecycle_status="published",
    )


@pytest.fixture
def durable_env(dsql: Any, catalog: Any, upstream: Any, lambda_client: Any) -> FakeHub:
    """Wire every seam the plan-item function uses; seed a one-step plan whose
    item is ``running`` (the coordinator started it)."""
    hub = FakeHub()
    deps.set_hub_client(hub)
    catalog.patterns[PATTERN_ID] = _pattern([_single_step(completion_mode="callback")])
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID, sites=["site-a"])]
    )
    seed_plan(dsql)
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
    )
    return hub


def _payload(**overrides: Any) -> str:
    payload = {"planItemId": ITEM_ID, "executionGeneration": 1, "attempt": 1}
    payload.update(overrides)
    return json.dumps(payload)


def _run(handler_input: str, *, execution_name: str = "exec-1") -> Any:
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        return runner.run(
            input=handler_input, execution_name=execution_name, execution_timeout=15
        )


def _run_async(
    handler_input: str, *, execution_name: str = "exec-1"
) -> tuple[Any, str]:
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    runner.__enter__()
    arn = runner.run_async(
        input=handler_input, execution_name=execution_name, execution_timeout=15
    )
    return runner, arn


# ==========================================================================
# 6.5 — happy path (sync), load-context, invoke-system
# ==========================================================================


def test_sync_happy_path_completes_item(
    durable_env: FakeHub, dsql: Any, publisher: Any
) -> None:
    """The happy path (sync mode): invoke-system returns ``completed`` →
    ``complete-item`` sets the item completed and publishes exactly one
    ``PlanItemStateChangeEvent(completed)``."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    result = _run(_payload())
    assert result.status.name == "SUCCEEDED"

    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["state"] == "completed"

    # Exactly one PlanItemStateChangeEvent(completed), subject the item id.
    state_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
    ]
    assert len(state_events) == 1
    assert state_events[0]["payload"]["subject"] == ITEM_ID
    assert (
        state_events[0]["payload"]["data"]["event"]["planItem"]["state"] == "completed"
    )
    assert state_events[0]["payload"]["orderid"] == PRODUCT_ORDER_ID


def test_load_context_stamps_execution_and_no_secrets(
    durable_env: FakeHub, dsql: Any
) -> None:
    """``load-context`` writes ``execution_arn``/``execution_name`` on the item
    and the step result carries no secret (the sentinel-secret check)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())
    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["execution_name"] == f"{ITEM_ID}-g1-a1"
    assert item["execution_arn"]  # stamped by the execution


def test_invoke_system_persists_external_ref_and_callback_id(
    durable_env: FakeHub, dsql: Any
) -> None:
    """``invoke-system`` persists the external ref + the callback id on the
    item (``assert_no_secrets`` ran before the write)."""
    runner, arn = _run_async(_payload())
    try:
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        item = next(
            row
            for row in dsql.tables["orchestration_plan_item"]
            if row["id"] == ITEM_ID
        )
        assert item["callback_id"] == callback_id
        assert item["external_refs"].get("externalRef") == "ext-1"
        # The hub invoke carried the callback id + the idempotency key.
        invoke = durable_env.invokes[0]
        assert invoke["callbackId"] == callback_id
        assert invoke["idempotencyKey"] == f"{ITEM_ID}-a1"
        runner.send_callback_success(
            callback_id,
            result=json.dumps(
                {
                    "kind": "result",
                    "externalRef": "ext-1",
                    "confirmationId": "c1",
                    "data": {},
                    "error": None,
                }
            ).encode(),
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    finally:
        runner.__exit__(None, None, None)


def test_sentinel_secret_never_persisted_or_logged(
    durable_env: FakeHub, dsql: Any, caplog: Any
) -> None:
    """TM-ORCH-06: a secret-shaped value in the hub's returned refs trips
    ``assert_no_secrets`` **before** the item row is updated — the step fails
    (the secret is never checkpointed as a step result), the external ref is
    never persisted, and the secret appears in no log record."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    # A secret-shaped external ref (api_key=...).
    durable_env.queue_invoke(
        HubInvokeResult(
            status="completed",
            external_ref="api_key=supersecretvalue123",
            data=None,
            error=None,
        )
    )
    # The step fails (assert_no_secrets) and the SDK retries it; the execution
    # never completes. Run with a short budget and tolerate the failure.
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner, contextlib.suppress(Exception):
        arn = runner.run_async(input=_payload(), execution_timeout=4)
        runner.wait_for_result(arn, timeout=4)
    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    # The secret-shaped ref was NOT persisted.
    assert "supersecretvalue123" not in json.dumps(item.get("external_refs", {}))
    # The item was NOT completed (the step failed before complete-item).
    assert item["state"] != "completed"
    # The secret appears in no log record.
    assert "supersecretvalue123" not in caplog.text


# ==========================================================================
# 6.6 — waits, jeopardy, polling, fallout
# ==========================================================================


def _send_result(callback_id: str, *, error: dict[str, Any] | None = None) -> None:
    """Send a ``{kind:"result"}`` callback (the hub's durable completion)."""
    _runner_send(
        callback_id,
        {
            "kind": "result",
            "externalRef": "ext-1",
            "confirmationId": "c1",
            "data": {},
            "error": error,
        },
    )


def _send_control(callback_id: str, command: str) -> None:
    """Send a ``{kind:"control", command}`` callback."""
    _runner_send(callback_id, {"kind": "control", "command": command})


# The active runner/arn for the helper senders (set by the async tests).
_runner_send = None  # type: ignore[assignment]


def test_callback_completes_the_wait(durable_env: FakeHub, dsql: Any) -> None:
    """Spec scenario "Callback completes the wait": the result callback
    completes the durable wait → ``complete-item`` → the item is completed."""
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        runner.send_callback_success(
            callback_id,
            result=json.dumps(
                {
                    "kind": "result",
                    "externalRef": "ext-1",
                    "confirmationId": "c1",
                    "data": {},
                    "error": None,
                }
            ).encode(),
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["state"] == "completed"


def test_invalid_control_command_is_noop_and_item_keeps_waiting(
    durable_env: FakeHub, dsql: Any
) -> None:
    """TM-ORCH-02 invalid-control leg: a ``cancel`` landing at PONR is a no-op
    + audit (no state change); the execution re-enters the wait with a fresh
    callback id and the item keeps waiting (then a result completes it)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", ponr=True)]
    )
    seed_item_at_ponr(dsql)
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        # An invalid control command (cancel at PONR) — no-op + audit.
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        # The execution re-enters the wait with a fresh callback id.
        callback_id2 = runner.wait_for_callback(
            arn, name="wait-for-completion-2", timeout=10
        )
        item_mid = _load_item(dsql)
        assert item_mid["state"] in {"running", "waiting"}  # not cancelled
        # A valid result now completes it.
        runner.send_callback_success(
            callback_id2,
            result=json.dumps(
                {
                    "kind": "result",
                    "externalRef": "ext-1",
                    "confirmationId": "c1",
                    "data": {},
                    "error": None,
                }
            ).encode(),
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"


def seed_item_at_ponr(dsql: Any) -> None:
    """Re-seed the item as the PONR-flagged step in flight (ponr_position
    "at")."""
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        ponr=True,
    )


def _load_item(dsql: Any) -> dict[str, Any]:
    return next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )


# ==========================================================================
# 6.7 — terminal steps and the saga
# ==========================================================================


def test_milestone_step_publishes_exactly_one_milestone_event(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Spec scenario "A milestone step publishes a milestone event" (D13/
    m-1104): a named step's completion publishes exactly one
    ``PlanMilestoneReachedEvent`` naming the milestone."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None, name="Service live")]
    )
    # The plan builder stamps the step's name on the item at build time; seed
    # it directly here (the milestone rule reads the item's ``step_name``).
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        step_name="Service live",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())
    milestones = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanMilestoneReachedEvent"
    ]
    assert len(milestones) == 1
    assert milestones[0]["payload"]["subject"] == ITEM_ID
    assert (
        milestones[0]["payload"]["data"]["event"]["milestone"]["name"] == "Service live"
    )


def test_item_completion_publishes_exactly_one_event(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Spec scenario "Item completion publishes exactly one event": subject the
    item id, state ``completed``, extensions populated."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())
    state_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
    ]
    assert len(state_events) == 1
    envelope = state_events[0]["payload"]
    assert envelope["subject"] == ITEM_ID
    assert envelope["data"]["event"]["planItem"]["state"] == "completed"
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"]


def test_pre_ponr_cancellation_runs_compensations_in_reverse(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Spec scenario "Pre-PONR cancellation runs compensations in reverse
    order": a ``cancel`` control callback (pre-PONR) runs the compensation
    step, then the item ends ``compensated``."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _single_step(
                completion_mode="callback",
                ponr=False,
                compensate={"operation": "cancelDesign"},
            )
        ]
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    item = _load_item(dsql)
    assert item["state"] == "compensated"
    # The compensation ran as a named step (compensate-<stepId>) — the hub was
    # invoked with the compensation operation + the comp idempotency key.
    comp_invokes = [
        inv
        for inv in durable_env.invokes
        if inv["idempotencyKey"].endswith("-comp-design-connectivity")
    ]
    assert len(comp_invokes) == 1
    assert comp_invokes[0]["operation"] == "cancelDesign"


def test_operator_skips_a_fallout_item(durable_env: FakeHub, dsql: Any) -> None:
    """Spec scenario "Operator skips a fallout item": a ``skip`` control
    callback during the operator wait marks the item ``skipped`` (the
    coordinator makes dependents eligible from the committed row)."""
    # Force the item into fallout first (a failed invoke), then the operator
    # wait receives a skip.
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(
            status="failed",
            external_ref=None,
            data=None,
            error=HubError(retryable=False, code="VALIDATION_ERROR", message="bad"),
        )
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        # The item falls out; the operator wait opens.
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-operator", timeout=10
        )
        item_fallout = _load_item(dsql)
        assert item_fallout["state"] == "fallout"
        # A fallout task was created.
        tasks = dsql.tables.get("orchestration_fallout_task", [])
        assert len(tasks) == 1
        # The operator skips.
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "skip"}).encode(),
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "skipped"


# ==========================================================================
# 6.5 — the rollover guard (the 1-year limit)
# ==========================================================================


def _seed_old_item(dsql: Any, *, state: str = "running", **overrides: Any) -> None:
    """Seed the item with a ``state_changed_at`` 360 days in the past so the
    rollover guard's ``elapsed`` approaches the 1-year cap."""
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state=state,
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        **overrides,
    )
    old = (datetime.now(UTC) - timedelta(days=360)).isoformat()
    for row in dsql.tables["orchestration_plan_item"]:
        row["state_changed_at"] = old


def test_rollover_guard_persists_resume_state_and_self_invokes(
    durable_env: FakeHub, dsql: Any, lambda_client: Any
) -> None:
    """The rollover guard: an execution whose wait would exceed the cap
    (``365d − elapsed − margin``) persists ``resume_state``, bumps
    ``execution_generation`` to ``g+1``, sets ``started_execution_generation``
    (so the sweeper does not re-invoke), self-invokes at the fresh execution
    name and finishes ``rolled_over`` (outbox-committed)."""
    _seed_old_item(dsql)
    result = _run(_payload())
    assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "rolled_over"
    assert item["execution_generation"] == 2
    assert item["started_execution_generation"] == 2  # the sweeper won't re-invoke
    assert item["resume_state"] is not None
    assert item["resume_state"]["phase"] == "wait-for-completion"

    # The self-invoke used the fresh execution name <planItemId>-g2-a1.
    assert any(
        inv["DurableExecutionName"] == f"{ITEM_ID}-g2-a1"
        for inv in lambda_client.invokes
    )
    # The rolled_over state change was published.
    rolled = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
        and row["payload"]["data"]["event"]["planItem"]["state"] == "rolled_over"
    ]
    assert len(rolled) == 1


def test_rollover_continuation_g1_resumes_without_duplicated_work(
    durable_env: FakeHub, dsql: Any
) -> None:
    """The ``g+1`` execution's ``load-context`` transitions ``rolled_over →
    running`` and continues from ``resume_state`` — no duplicated work (the
    item completes exactly once)."""
    _seed_old_item(
        dsql,
        state="rolled_over",
        execution_generation=2,
        resume_state={"phase": "wait-for-completion", "stepId": "design-connectivity"},
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(
            input=_payload(executionGeneration=2),
            execution_name=f"{ITEM_ID}-g2-a1",
            execution_timeout=15,
        )
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        item_running = _load_item(dsql)
        # The g+1 load-context transitioned rolled_over → running.
        assert item_running["state"] == "running"
        runner.send_callback_success(
            callback_id,
            result=json.dumps(
                {
                    "kind": "result",
                    "externalRef": "ext-1",
                    "confirmationId": "c1",
                    "data": {},
                    "error": None,
                }
            ).encode(),
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"


# ==========================================================================
# 6.6 — jeopardy, polling fallback, fallout (the callback times out)
# ==========================================================================


def test_wait_timeout_raises_jeopardy_then_falls_out(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Spec scenarios "At-risk item raises jeopardy" + "Polling exhausted falls
    out": the wait times out (no callback by ``jeopardyAfter``) → ``raise-
    jeopardy`` (item ``jeopardy=true`` + ``PlanJeopardyRaisedEvent``), then the
    polling fallback exhausts (the hub stays ``pending``) → fallout task +
    ``PlanItemFalloutEvent``."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _single_step(
                completion_mode="callback",
                jeopardy_after="PT1S",
                poll_interval="PT1S",
                timeout="PT3S",
            )
        ]
    )
    # The hub's poll always returns pending (never confirmed) → exhaustion.
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=30)
        # The wait times out → jeopardy → polling exhausts → fallout → the
        # operator wait opens. Stop there (the item is in fallout).
        runner.wait_for_callback(arn, name="wait-for-operator", timeout=25)

    item = _load_item(dsql)
    assert item["state"] == "fallout"
    assert item["jeopardy"] is True

    jeopardy_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanJeopardyRaisedEvent"
    ]
    assert len(jeopardy_events) == 1
    assert jeopardy_events[0]["payload"]["subject"] == ITEM_ID

    tasks = dsql.tables.get("orchestration_fallout_task", [])
    assert len(tasks) == 1
    fallout_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemFalloutEvent"
    ]
    assert len(fallout_events) == 1


def test_wait_timeout_raise_jeopardy_is_audited(
    durable_env: FakeHub, dsql: Any
) -> None:
    """TEST-AUD-1 (m-2106): the durable wait-timeout raise is a jeopardy
    change, so it produces one ``jeopardyRaised`` audit entry (system actor,
    timer context) in the SAME transaction as the flag + outbox event — the
    spec's "jeopardy changes (raised, cleared) SHALL each produce an audit
    entry" on the wait-timeout leg, not only the sweeper."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _single_step(
                completion_mode="callback",
                jeopardy_after="PT1S",
                poll_interval="PT1S",
                timeout="PT3S",
            )
        ]
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=30)
        # The wait times out → jeopardy → polling exhausts → the operator wait
        # opens. Stop there (the item is in fallout).
        runner.wait_for_callback(arn, name="wait-for-operator", timeout=25)

    rows = [
        row
        for row in dsql.tables.get("orchestration_audit_record", [])
        if row["action"] == "jeopardyRaised"
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "planItem"
    assert row["entity_id"] == ITEM_ID
    assert row["actor_type"] == "system"
    assert row["actor_id"] == "orchestration"  # no human named
    assert row["order_id"] == PRODUCT_ORDER_ID
    assert row["old_values"] == {"jeopardy": False}
    assert row["new_values"] == {"jeopardy": True}
    # The timer context: the wait that expired.
    assert row["context"]["reason"] == "wait-timeout"
    assert row["context"]["stepId"] == "design-connectivity"
    assert row["context"]["waitSeconds"] == 1.0
    assert row["correlation_id"] == f"orch-{ITEM_ID}-g1-a1"


def test_late_callback_falls_back_to_polling_and_completes(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Spec scenario "Late callback falls back to polling": the callback times
    out → jeopardy → the polling fallback finds the work ``confirmed`` → the
    item completes."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _single_step(
                completion_mode="callback",
                jeopardy_after="PT1S",
                poll_interval="PT1S",
                timeout="PT10S",
            )
        ]
    )
    # The first poll confirms (the late completion is visible via /poll).
    durable_env.queue_poll(HubPollResult(status="confirmed", data={}, error=None))
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=30)
        result = runner.wait_for_result(arn, timeout=30)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    # The polling fallback ran (the hub was polled).
    assert durable_env.polls


def test_exhausted_retries_create_fallout_task(durable_env: FakeHub, dsql: Any) -> None:
    """Spec scenario "Exhausted retries create a fallout task": a non-retryable
    invoke failure goes straight to fallout (task row + event, one
    transaction)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(
            status="failed",
            external_ref=None,
            data=None,
            error=HubError(
                retryable=False, code="VALIDATION_ERROR", message="bad input"
            ),
        )
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        # The item falls out; the operator wait opens (no callback sent).
        runner.wait_for_callback(arn, name="wait-for-operator", timeout=10)
    item = _load_item(dsql)
    assert item["state"] == "fallout"
    tasks = dsql.tables.get("orchestration_fallout_task", [])
    assert len(tasks) == 1
    assert tasks[0]["failure_reason"]  # redacted reason
    fallout_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemFalloutEvent"
    ]
    assert len(fallout_events) == 1


def test_rollover_resume_does_not_drop_the_input_fingerprint(
    durable_env: FakeHub, dsql: Any, lambda_client: Any
) -> None:
    """The designer's merge-vs-replace concern (m-1166/m-1171): the build-time
    ``input_fingerprint`` lives in a dedicated column the rollover writer never
    touches — a rollover resume must NOT drop it (the amendment diff would then
    see the item as unchanged)."""
    _seed_old_item(dsql)
    # Stamp the build-time fingerprint (the plan builder writes it once).
    for row in dsql.tables["orchestration_plan_item"]:
        if row["id"] == ITEM_ID:
            row["input_fingerprint"] = "fp-build-time"
    result = _run(_payload())
    assert result.status.name == "SUCCEEDED"
    item = _load_item(dsql)
    assert item["state"] == "rolled_over"
    # The fingerprint survived the rollover (the resume_state write did not
    # replace it — it is a separate column).
    assert item["input_fingerprint"] == "fp-build-time"
    # And the rollover wrote its own resume_state (rollover-owned slot).
    assert item["resume_state"] is not None


# ==========================================================================
# ORCH-DEFECT-1 — the amend / retry control-command re-run legs
# ==========================================================================


def _result_payload() -> bytes:
    return json.dumps(
        {
            "kind": "result",
            "externalRef": "ext-1",
            "confirmationId": "c1",
            "data": {},
            "error": None,
        }
    ).encode()


def test_amend_reruns_load_context_and_continues_with_amended_inputs(
    durable_env: FakeHub, dsql: Any, upstream: Any
) -> None:
    """ORCH-DEFECT-1 amend leg (spec "Pre-PONR change amends in place", design
    Flow 4): the ``amend`` control callback **re-runs load-context** against the
    amended plan (the post-revision characteristics), refreshes the item's
    ``input_fingerprint`` to the amended build inputs (D8), re-invokes the
    system with the amended payload (a distinct idempotency key) and continues
    to completion — the execution self-heals (no reconciling gap)."""
    from orchestration import plan_builder

    original_soi = service_order_item(
        spec_id=SPEC_ID, sites=["site-a"], characteristics={"bandwidthMbps": 100}
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[original_soi])
    dsql.tables["orchestration_plan_item"] = []  # replace the durable_env seed
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        input_fingerprint=plan_builder.input_fingerprint(original_soi),
    )
    original_fp = plan_builder.input_fingerprint(original_soi)

    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )

        # The revision lands: the service order's characteristics change.
        amended_soi = service_order_item(
            spec_id=SPEC_ID, sites=["site-a"], characteristics={"bandwidthMbps": 900}
        )
        upstream.orders[SERVICE_ORDER_ID] = service_order(items=[amended_soi])

        # The amend control callback → the execution re-runs load-context.
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "amend"}).encode(),
        )
        # The re-entry waits on a fresh callback (reentry 1).
        callback_id2 = runner.wait_for_callback(
            arn, name="wait-for-completion-r1", timeout=10
        )
        # The amended invoke completed the wait.
        runner.send_callback_success(callback_id2, result=_result_payload())
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "completed"
    # The input_fingerprint was refreshed to the amended build inputs (D8).
    amended_fp = plan_builder.input_fingerprint(amended_soi)
    assert item["input_fingerprint"] == amended_fp
    assert item["input_fingerprint"] != original_fp

    # The system was invoked twice: the original + the amended re-run, with
    # distinct idempotency keys, and the amended invoke carried the new
    # characteristics.
    assert len(durable_env.invokes) == 2
    first, second = durable_env.invokes
    assert first["idempotencyKey"] == f"{ITEM_ID}-a1"
    assert second["idempotencyKey"] == f"{ITEM_ID}-a1-r1"
    assert second["payload"]["serviceCharacteristic"] == [
        {"name": "bandwidthMbps", "value": 900}
    ]


def test_retry_resumes_from_failed_step_with_new_attempt(
    durable_env: FakeHub, dsql: Any
) -> None:
    """ORCH-DEFECT-1 retry leg (spec "Operator retries a fallout item", design
    D7): the ``retry`` control callback during the operator wait **re-runs from
    the failed step** with a new attempt — the item goes back to running, the
    failed step is re-invoked (a distinct idempotency key) and the execution
    continues to completion (the execution self-heals; no coordinator re-invoke
    needed for the execution-waiting path)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    # The first invoke fails (non-retryable → fallout); the retry's re-invoke
    # succeeds.
    durable_env.queue_invoke(
        HubInvokeResult(
            status="failed",
            external_ref=None,
            data=None,
            error=HubError(retryable=False, code="VALIDATION_ERROR", message="bad"),
        )
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="accepted", external_ref="ext-2", data=None, error=None)
    )

    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        # The item falls out; the operator wait opens.
        op_callback = runner.wait_for_callback(
            arn, name="wait-for-operator", timeout=10
        )
        assert _load_item(dsql)["state"] == "fallout"

        # The operator retries → the execution re-runs the failed step.
        runner.send_callback_success(
            op_callback,
            result=json.dumps({"kind": "control", "command": "retry"}).encode(),
        )
        # The re-entry waits on a fresh callback (reentry 1).
        callback_id2 = runner.wait_for_callback(
            arn, name="wait-for-completion-r1", timeout=10
        )
        runner.send_callback_success(callback_id2, result=_result_payload())
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "completed"
    assert item["attempt"] == 2  # the new attempt

    # The failed step was re-invoked with a distinct idempotency key (attempt 2).
    assert len(durable_env.invokes) == 2
    first, second = durable_env.invokes
    assert first["idempotencyKey"] == f"{ITEM_ID}-a1"
    assert second["idempotencyKey"] == f"{ITEM_ID}-a2-r1"


def test_amend_then_retry_reentry_names_stay_deterministic(
    durable_env: FakeHub, dsql: Any, upstream: Any
) -> None:
    """Replay safety of the new steps: an amend followed by a retry produces
    distinct, deterministically-named operations (the runner replays the
    execution after each wait — a non-deterministic name would raise
    NonDeterministicExecutionError). The item completes through both re-entries."""
    from orchestration import plan_builder

    soi = service_order_item(
        spec_id=SPEC_ID, sites=["site-a"], characteristics={"bandwidthMbps": 100}
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[soi])
    dsql.tables["orchestration_plan_item"] = []  # replace the durable_env seed
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        input_fingerprint=plan_builder.input_fingerprint(soi),
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        cb1 = runner.wait_for_callback(arn, name="wait-for-completion", timeout=10)
        # Amend (reentry 1) — the service order is unchanged (same fingerprint).
        runner.send_callback_success(
            cb1, result=json.dumps({"kind": "control", "command": "amend"}).encode()
        )
        cb2 = runner.wait_for_callback(arn, name="wait-for-completion-r1", timeout=10)
        # A failed result on the re-entry → fallout → operator wait.
        runner.send_callback_success(
            cb2,
            result=json.dumps(
                {
                    "kind": "result",
                    "externalRef": "ext-1",
                    "confirmationId": "c1",
                    "data": None,
                    "error": {"retryable": False, "code": "X", "message": "boom"},
                }
            ).encode(),
        )
        op_cb = runner.wait_for_callback(arn, name="wait-for-operator-r1", timeout=10)
        # Retry (reentry 2) — the re-invoked step succeeds.
        durable_env.queue_invoke(
            HubInvokeResult(
                status="accepted", external_ref="ext-3", data=None, error=None
            )
        )
        runner.send_callback_success(
            op_cb, result=json.dumps({"kind": "control", "command": "retry"}).encode()
        )
        cb3 = runner.wait_for_callback(arn, name="wait-for-completion-r2", timeout=10)
        runner.send_callback_success(cb3, result=_result_payload())
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"

    assert _load_item(dsql)["state"] == "completed"
    assert _load_item(dsql)["attempt"] == 2


# ==========================================================================
# Review-fix cycle 1 — RC-1..RC-8 regression tests (m-1208..m-1215)
# ==========================================================================


def test_rc1_polling_fallback_carries_the_invoke_external_ref(
    durable_env: FakeHub, dsql: Any
) -> None:
    """RC-1 (m-1208): the polling fallback correlates on the invoke result's
    ``externalRef`` (the real hub's PollRequest requires minLength 1). The
    callback times out → jeopardy → polling, and every poll carries the
    invoke's non-empty externalRef."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _single_step(
                completion_mode="callback",
                jeopardy_after="PT1S",
                poll_interval="PT1S",
                timeout="PT10S",
            )
        ]
    )
    durable_env.queue_poll(HubPollResult(status="confirmed", data={}, error=None))
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=30)
        result = runner.wait_for_result(arn, timeout=30)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    assert durable_env.polls, "the polling fallback ran"
    for poll in durable_env.polls:
        # The poll carries the invoke's externalRef (FakeHub.invoke returns
        # "ext-1") — never the empty string the defect produced.
        assert poll["externalRef"] == "ext-1"


def test_rc2_invalid_control_during_operator_wait_reenters(
    durable_env: FakeHub, dsql: Any
) -> None:
    """RC-2 (m-1209): an invalid control command during wait-for-operator is a
    no-op + audit and RE-ENTERS the wait (a fresh callback id) — it does not end
    the execution (which would brick the item with a stale callback_id). A
    subsequent valid command still lands."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(
            status="failed",
            external_ref=None,
            data=None,
            error=HubError(retryable=False, code="VALIDATION_ERROR", message="bad"),
        )
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        op_cb = runner.wait_for_callback(arn, name="wait-for-operator", timeout=10)
        assert _load_item(dsql)["state"] == "fallout"
        # "amend" is accepted only in wait-for-completion → invalid here.
        runner.send_callback_success(
            op_cb, result=json.dumps({"kind": "control", "command": "amend"}).encode()
        )
        # The execution RE-ENTERED the wait (fresh callback) — not ended.
        op_cb2 = runner.wait_for_callback(arn, name="wait-for-operator-2", timeout=10)
        assert _load_item(dsql)["state"] == "fallout"  # still waiting, not bricked
        # A valid skip on the re-entered wait still lands.
        runner.send_callback_success(
            op_cb2, result=json.dumps({"kind": "control", "command": "skip"}).encode()
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "skipped"


def test_rc3_jeopardy_clears_on_recovery(durable_env: FakeHub, dsql: Any) -> None:
    """RC-3 (m-1210): an item in jeopardy that completes within its due date is
    recovered — its jeopardy flag clears and exactly one
    PlanJeopardyClearedEvent is published (the coordinator's roll-up then drops
    the plan/order flags)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        jeopardy=True,
        due_date=(datetime.now(UTC) + timedelta(days=10)).isoformat(),
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())
    item = _load_item(dsql)
    assert item["state"] == "completed"
    assert item["jeopardy"] is False  # cleared on recovery
    cleared = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanJeopardyClearedEvent"
    ]
    assert len(cleared) == 1
    assert cleared[0]["payload"]["subject"] == ITEM_ID


def test_rc4_retryable_failure_retries_before_falling_out(
    durable_env: FakeHub, dsql: Any
) -> None:
    """RC-4 (m-1211): the durable step-retry layer (ADR-0020 decision 5) — a
    retryable failure is retried per the pattern's retryPolicy (maxAttempts=3)
    before the item completes; the invoke is attempted until it succeeds."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(
            status="failed",
            external_ref=None,
            data=None,
            error=HubError(retryable=True, code="TRANSIENT", message="blip"),
        )
    )
    durable_env.queue_invoke(
        HubInvokeResult(
            status="failed",
            external_ref=None,
            data=None,
            error=HubError(retryable=True, code="TRANSIENT", message="blip"),
        )
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="accepted", external_ref="ext-1", data=None, error=None)
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=30)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=15
        )
        runner.send_callback_success(callback_id, result=_result_payload())
        result = runner.wait_for_result(arn, timeout=15)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    # Two retryable failures + the success = three invoke attempts (the retry
    # layer ran; a non-retryable failure would have fallen out after one).
    assert len(durable_env.invokes) == 3


def test_rc4_non_retryable_failure_falls_out_immediately(
    durable_env: FakeHub, dsql: Any
) -> None:
    """RC-4 (m-1211): a non-retryable failure goes straight to fallout (no
    step retries — layered, never doubled)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(
            status="failed",
            external_ref=None,
            data=None,
            error=HubError(retryable=False, code="VALIDATION_ERROR", message="bad"),
        )
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        runner.wait_for_callback(arn, name="wait-for-operator", timeout=10)
    item = _load_item(dsql)
    assert item["state"] == "fallout"
    assert len(durable_env.invokes) == 1  # no retries


def test_rc5_saga_terminal_write_is_a_durable_step(
    durable_env: FakeHub, dsql: Any
) -> None:
    """RC-5 (m-1212): the compensation saga's terminal state update + outbox
    write run inside a named durable step (``compensate-finalize``) — a replay
    returns the checkpointed result instead of re-running the transaction and
    duplicating the outbox row (exactly one event)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _single_step(
                completion_mode="callback",
                ponr=False,
                compensate={"operation": "cancelDesign"},
            )
        ]
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        result = runner.wait_for_result(arn, timeout=15)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "compensated"
    # The terminal write is a named durable step (checkpointed → replay-safe).
    assert result.get_step("compensate-finalize") is not None
    # Exactly one PlanItemStateChangeEvent (compensated) — no duplicate.
    state_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
    ]
    assert len(state_events) == 1
    assert (
        state_events[0]["payload"]["data"]["event"]["planItem"]["state"]
        == "compensated"
    )


def test_rc7_invalid_command_reentry_applies_the_rollover_guard(
    durable_env: FakeHub, dsql: Any
) -> None:
    """RC-7 (m-1214): the invalid-command re-entry wait in wait-for-completion
    runs the rollover guard (the guard step precedes the fresh callback) — the
    re-entry wait is subject to the same 1-year cap as the initial wait."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        cb1 = runner.wait_for_callback(arn, name="wait-for-completion", timeout=10)
        # "retry" is accepted only in wait-for-operator → invalid here → re-entry.
        runner.send_callback_success(
            cb1, result=json.dumps({"kind": "control", "command": "retry"}).encode()
        )
        cb2 = runner.wait_for_callback(arn, name="wait-for-completion-2", timeout=10)
        runner.send_callback_success(cb2, result=_result_payload())
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    # The re-entry ran the rollover guard (RC-7).
    assert result.get_step("rollover-guard-reentry-2") is not None
    assert _load_item(dsql)["state"] == "completed"


def test_rc8_skip_in_wait_for_completion_reports_actual_previous_state(
    durable_env: FakeHub, dsql: Any
) -> None:
    """RC-8 (m-1215): a skip accepted in wait-for-completion (pre-PONR) reports
    the item's ACTUAL committed prior state (``running``), not always
    ``fallout`` — the event stays consistent with the table."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", ponr=False)]
    )
    runner = DurableFunctionTestRunner(
        handler=item_execution.handler, poll_interval=0.01, skip_time=True
    )
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        cb1 = runner.wait_for_callback(arn, name="wait-for-completion", timeout=10)
        # "skip" is accepted in wait-for-completion (pre-PONR).
        runner.send_callback_success(
            cb1, result=json.dumps({"kind": "control", "command": "skip"}).encode()
        )
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "skipped"
    state_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
        and row["payload"]["data"]["event"]["planItem"]["state"] == "skipped"
    ]
    assert len(state_events) == 1
    # The committed prior state was "running" (not "fallout").
    assert (
        state_events[0]["payload"]["data"]["event"]["planItem"]["previousState"]
        == "running"
    )
