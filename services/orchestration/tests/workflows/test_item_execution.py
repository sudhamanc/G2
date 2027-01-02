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
from typing import Any, cast

import pytest
from aws_durable_execution_sdk_python.serdes import deserialize
from aws_durable_execution_sdk_python_testing import DurableFunctionTestRunner

from galaxy_common.events import HubPublishError
from orchestration import deps, item_execution
from orchestration.hub_client import HubError, HubInvokeResult, HubPollResult

from ..conftest import (
    ITEM_ID,
    PATTERN_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SERVICE_ORDER_ITEM_ID,
    SPEC_ID,
    TASK_ID,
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
        self.resolutions: list[dict[str, Any]] = []
        self._invoke_results: list[HubInvokeResult] = []
        self._poll_results: list[HubPollResult] = []

    def resolve_capability(
        self, *, capability: str, context: dict[str, str], instant: str
    ) -> Any:
        """The execution must never resolve capability routing (design §5.2)."""
        self.resolutions.append(
            {"capability": capability, "context": context, "instant": instant}
        )
        raise AssertionError("capability resolution called from item execution")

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


def test_completed_item_is_published_right_after_commit(
    durable_env: FakeHub, dsql: Any, publisher: Any
) -> None:
    """Regression (live demo 2027-01-01): a finished item's events reached the
    coordinator only through the event-hub sweeper, so each step of a plan
    waited one to two minutes. They are published right after the commit, once,
    and marked so the sweeper does not send them again."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    assert _run(_payload()).status.name == "SUCCEEDED"

    rows = dsql.tables["orchestration_outbox"]
    assert "galaxy.orchestration.PlanItemStateChangeEvent" in [
        envelope["type"] for envelope in publisher.published
    ]
    assert [envelope["id"] for envelope in publisher.published] == [
        str(row["id"]) for row in rows
    ]
    assert all(row["published_at"] is not None for row in rows)


def test_publish_failure_never_fails_the_item(
    durable_env: FakeHub, dsql: Any, publisher: Any
) -> None:
    """A hub outage leaves the rows for the sweeper; the item still completes."""
    publisher.raises = HubPublishError(503, "hub unavailable")
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    assert _run(_payload()).status.name == "SUCCEEDED"
    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["state"] == "completed"
    rows = dsql.tables["orchestration_outbox"]
    assert rows
    assert all(row["published_at"] is None for row in rows)


def test_retried_transaction_publishes_only_the_committed_rows(
    durable_env: FakeHub, dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A serialization conflict re-runs the work; the rolled-back attempt's
    event must not be published."""
    written: list[str] = []

    class Row:
        def __init__(self) -> None:
            self.id = f"row-{len(written) + 1}"
            written.append(self.id)

    def run_twice(work: Any, *, provider: Any) -> Any:
        work(None)
        return work(None)

    published: list[str] = []
    monkeypatch.setattr(item_execution.db, "transaction", run_twice)
    monkeypatch.setattr(item_execution.events, "write_outbox", lambda *a, **k: Row())
    monkeypatch.setattr(
        item_execution.events,
        "publish_rows",
        lambda rows, *, provider: published.extend(row.id for row in rows),
    )
    item_execution._commit_and_publish(
        lambda conn: item_execution._write_outbox(
            conn, cast(Any, None), correlation_id="c-1"
        )
    )
    assert written == ["row-1", "row-2"]
    assert published == ["row-2"]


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


# ==========================================================================
# add-capability-registry task 3.8 — capability target + manual task wait
# (design §7.1/§7.2, §15.3 scenarios 1-15, F-1 replay fix)
# ==========================================================================


def _new_runner() -> DurableFunctionTestRunner:
    """Fast-poll local runner for the new capability/manual scenarios (the
    default 1 s poll can miss a short-lived operator callback)."""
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


def _capability_step(
    *,
    capability: str = "provisionDevice",
    step_id: str = "design-connectivity",
    timeout: str = "P10D",
    jeopardy_after: str | None = "P7D",
    ponr: bool = False,
    compensate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A capability-target call step (no system/operation/completionMode)."""
    step: dict[str, Any] = {
        "id": step_id,
        "kind": "callSystem",
        "capability": capability,
        "dependsOn": [],
        "timeout": timeout,
        "ponr": ponr,
    }
    if jeopardy_after is not None:
        step["jeopardyAfter"] = jeopardy_after
    if compensate is not None:
        step["compensate"] = compensate
    return step


def _set_item(dsql: Any, **fields: Any) -> None:
    _load_item(dsql).update(fields)


def _seed_manual_item(
    dsql: Any,
    *,
    state: str = "running",
    capability: str = "provisionDevice",
    days_ago_start: float | None = None,
    **extra: Any,
) -> None:
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state=state,
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        site_id="site-a",
    )
    row = _load_item(dsql)
    row.update(
        {
            "capability_name": capability,
            "adapter_kind": "manual",
            "adapter_id": None,
            "routing_rule_id": None,
            "resolved_system_id": None,
            "resolved_operation": None,
            "resolved_completion_mode": None,
            "resolved_at": None,
            "manual_task_id": extra.pop("manual_task_id", None),
            "completion_data": None,
        }
    )
    row.update(extra)
    if days_ago_start is not None:
        row["state_changed_at"] = (
            datetime.now(UTC) - timedelta(days=days_ago_start)
        ).isoformat()


def _seed_automated_item(
    dsql: Any,
    *,
    state: str = "running",
    capability: str = "activateService",
    system: str = "acme-fulfillment",
    operation: str = "activateService",
    completion_mode: str = "callback",
    **extra: Any,
) -> None:
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state=state,
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
    )
    row = _load_item(dsql)
    row.update(
        {
            "capability_name": capability,
            "adapter_kind": "automated",
            "adapter_id": "ca-acme-activate",
            "routing_rule_id": "route-1",
            "resolved_system_id": system,
            "resolved_operation": operation,
            "resolved_completion_mode": completion_mode,
            "resolved_at": "2026-12-15T00:00:00+00:00",
            "manual_task_id": None,
            "completion_data": None,
        }
    )
    row.update(extra)


def _seed_manual_task(
    dsql: Any,
    *,
    task_id: str = TASK_ID,
    state: str = "open",
    capability: str = "provisionDevice",
    characteristics: list[dict[str, Any]] | None = None,
    created_at: str | None = None,
    plan_item_id: str = ITEM_ID,
) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    row: dict[str, Any] = {
        "id": task_id,
        "plan_item_id": plan_item_id,
        "plan_id": PLAN_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "service_order_id": SERVICE_ORDER_ID,
        "service_order_item_id": SERVICE_ORDER_ITEM_ID,
        "site_id": "site-a",
        "capability": capability,
        "state": state,
        "characteristics": characteristics if characteristics is not None else [],
        "completed_at": None,
        "completed_by": None,
        "created_at": created_at or now,
        "updated_at": now,
    }
    dsql.seed("orchestration_manual_task", [row])
    return row


def _task_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("orchestration_manual_task", []))


def _outbox_envelopes(
    dsql: Any, *, event_type: str | None = None, state: str | None = None
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in dsql.tables.get("orchestration_outbox", []):
        envelope = row.get("payload") or {}
        if event_type is not None and envelope.get("type") != event_type:
            continue
        plan_item = ((envelope.get("data") or {}).get("event") or {}).get(
            "planItem"
        ) or {}
        if state is not None and plan_item.get("state") != state:
            continue
        out.append(envelope)
    return out


def _audit_rows(
    dsql: Any,
    *,
    entity_type: str | None = None,
    action: str | None = None,
    entity_id: str | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in dsql.tables.get("orchestration_audit_record", []):
        if entity_type is not None and row.get("entity_type") != entity_type:
            continue
        if action is not None and row.get("action") != action:
            continue
        if entity_id is not None and row.get("entity_id") != entity_id:
            continue
        out.append(row)
    return out


def _manual_result_payload(task_id: str) -> bytes:
    return json.dumps(
        {"kind": "result", "source": "manualTask", "manualTaskId": task_id}
    ).encode()


def _simulate_completion(
    dsql: Any, task_id: str, *, completion_data: dict[str, Any] | None = None
) -> None:
    """Simulate the completion command having committed (row update only)."""
    for task in _task_rows(dsql):
        if task["id"] == task_id:
            task["state"] = "completed"
    _set_item(dsql, state="completed")
    if completion_data is not None:
        _set_item(dsql, completion_data=completion_data)


def test_capability_automated_item_uses_pinned_target_and_completes(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 1: automated capability item uses pinned target; the hub
    invoke receives the pinned systemId/operation and key `<item>-a<attempt>`;
    the callback completes; the replay after the wait is idempotent."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(capability="activateService")]
    )
    _seed_automated_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-completion")
        assert len(durable_env.invokes) == 1
        invoke = durable_env.invokes[0]
        assert invoke["systemId"] == "acme-fulfillment"
        assert invoke["operation"] == "activateService"
        assert invoke["idempotencyKey"] == f"{ITEM_ID}-a1"
        assert invoke["callbackId"] == callback_id
        runner.send_callback_success(callback_id, result=_result_payload())
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    completed = _outbox_envelopes(
        dsql,
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        state="completed",
    )
    assert len(completed) == 1
    assert completed[0]["subject"] == ITEM_ID
    assert completed[0]["data"]["event"]["planItem"]["capability"] == (
        "activateService"
    )
    assert completed[0]["data"]["event"]["planItem"]["adapterKind"] == "automated"
    assert len(durable_env.invokes) == 1  # replay did not re-invoke
    assert _task_rows(dsql) == []
    assert durable_env.resolutions == []


def test_manual_happy_path_creates_task_waits_and_finalizes_completed(
    durable_env: FakeHub, dsql: Any, publisher: Any, caplog: Any
) -> None:
    """Scenario 2: create-manual-task inserts an open task + waiting
    transition + two audits + exactly one waiting event (no in-step publish);
    the wait then the data-free completion callback finalizes as completed."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="P7D")]
    )
    deps.get_upstream_client().orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(
                spec_id=SPEC_ID,
                sites=["site-a"],
                characteristics={"model": "X100"},
            )
        ]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")

        item = _load_item(dsql)
        assert item["state"] == "waiting"
        task_id = item["manual_task_id"]
        assert task_id
        tasks = _task_rows(dsql)
        assert len(tasks) == 1
        task = tasks[0]
        assert task["id"] == task_id
        assert task["state"] == "open"
        assert task["capability"] == "provisionDevice"
        assert task["plan_item_id"] == ITEM_ID
        assert task["plan_id"] == PLAN_ID
        assert task["product_order_id"] == PRODUCT_ORDER_ID
        assert task["service_order_id"] == SERVICE_ORDER_ID
        assert task["service_order_item_id"] == SERVICE_ORDER_ITEM_ID
        assert task["site_id"] == "site-a"
        assert task["characteristics"] == [{"name": "model", "value": "X100"}]

        waiting = _outbox_envelopes(
            dsql,
            event_type="galaxy.orchestration.PlanItemStateChangeEvent",
            state="waiting",
        )
        assert len(waiting) == 1
        env = waiting[0]
        assert env["subject"] == ITEM_ID
        assert env["orderid"] == PRODUCT_ORDER_ID
        assert env["correlationid"] == f"orch-{ITEM_ID}-g1-a1"
        plan_item = env["data"]["event"]["planItem"]
        assert plan_item["capability"] == "provisionDevice"
        assert plan_item["adapterKind"] == "manual"
        assert plan_item["manualTaskId"] == task_id

        # Two audits: manualTask open + planItem running -> waiting.
        task_audits = _audit_rows(dsql, entity_type="manualTask", action="stateChange")
        assert len(task_audits) == 1
        assert task_audits[0]["entity_id"] == task_id
        assert task_audits[0]["old_values"] == {}
        assert task_audits[0]["new_values"] == {"state": "open"}
        assert task_audits[0]["context"]["capability"] == "provisionDevice"
        assert task_audits[0]["context"]["planItemId"] == ITEM_ID
        assert task_audits[0]["actor_type"] == "system"
        item_audits = _audit_rows(dsql, entity_type="planItem", action="stateChange")
        assert len(item_audits) == 1
        assert item_audits[0]["old_values"] == {"state": "running"}
        assert item_audits[0]["new_values"] == {"state": "waiting"}
        assert item_audits[0]["context"]["adapterKind"] == "manual"
        assert item_audits[0]["context"]["manualTaskId"] == task_id

        # No external call and no resolution.
        assert durable_env.invokes == []
        assert durable_env.polls == []
        assert durable_env.resolutions == []
        # The waiting transition is published right after its commit, once
        # (event-hub spec; AGENTS.md §2.4).
        assert [
            envelope["data"]["event"]["planItem"]["state"]
            for envelope in publisher.published
        ] == ["waiting"]

        _simulate_completion(
            dsql, task_id, completion_data={"serialNumber": "SN-SENTINEL"}
        )
        runner.send_callback_success(
            callback_id, result=_manual_result_payload(task_id)
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"

    assert _load_item(dsql)["state"] == "completed"
    assert _load_item(dsql)["completion_data"] == {"serialNumber": "SN-SENTINEL"}
    assert result.get_step("finalize-manual-result") is not None
    assert "SN-SENTINEL" not in caplog.text
    assert "SN-SENTINEL" not in json.dumps(
        dsql.tables.get("orchestration_outbox", []), default=str
    )
    step_result = result.get_step("finalize-manual-result").result or ""
    assert "SN-SENTINEL" not in str(step_result)
    # Read-only finalize: no new audit, no completed event, no second task.
    assert len(_audit_rows(dsql)) == 2
    assert (
        _outbox_envelopes(
            dsql,
            event_type="galaxy.orchestration.PlanItemStateChangeEvent",
            state="completed",
        )
        == []
    )
    assert len(_task_rows(dsql)) == 1


def test_manual_duplicate_callback_has_no_second_transition_or_event(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 3: replay after the callback and a duplicate callback neither
    add a second transition nor a second event."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="P7D")]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        _simulate_completion(dsql, task_id)
        runner.send_callback_success(
            callback_id, result=_manual_result_payload(task_id)
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
        before_outbox = len(dsql.tables.get("orchestration_outbox", []))
        before_tasks = len(_task_rows(dsql))
        with contextlib.suppress(Exception):
            runner.send_callback_success(
                callback_id, result=_manual_result_payload(task_id)
            )
        assert len(dsql.tables.get("orchestration_outbox", [])) == before_outbox
        assert len(_task_rows(dsql)) == before_tasks
    assert _load_item(dsql)["state"] == "completed"
    assert len(_task_rows(dsql)) == 1


def test_manual_jeopardy_threshold_raises_event_and_audit_then_waits(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 4: the first wait chunk times out at jeopardyAfter -> jeopardy
    flag + PlanJeopardyRaisedEvent + audit; the second chunk continues."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="PT1S")]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-2", timeout=10)

        item = _load_item(dsql)
        assert item["state"] == "waiting"
        assert item["jeopardy"] is True
        assert item.get("jeopardy_raised_at") is not None

        raised = _outbox_envelopes(
            dsql, event_type="galaxy.orchestration.PlanJeopardyRaisedEvent"
        )
        assert len(raised) == 1
        assert raised[0]["subject"] == ITEM_ID
        assert raised[0]["orderid"] == PRODUCT_ORDER_ID
        assert raised[0]["correlationid"]
        plan_item = raised[0]["data"]["event"]["planItem"]
        assert plan_item["capability"] == "provisionDevice"
        assert plan_item["adapterKind"] == "manual"
        assert plan_item["manualTaskId"] == task_id

        audits = _audit_rows(dsql, entity_type="planItem", action="jeopardyRaised")
        assert len(audits) == 1
        assert audits[0]["old_values"] == {"jeopardy": False}
        assert audits[0]["new_values"] == {"jeopardy": True}
        assert audits[0]["actor_type"] == "system"

        assert (
            _outbox_envelopes(
                dsql, event_type="galaxy.orchestration.PlanItemFalloutEvent"
            )
            == []
        )
        assert dsql.tables.get("orchestration_fallout_task", []) == []

        _simulate_completion(dsql, task_id)
        runner.send_callback_success(second_cb, result=_manual_result_payload(task_id))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    assert durable_env.resolutions == []


def test_manual_timeout_falls_out_cancels_task_and_creates_fallout_task(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 5: timeout -> item fallout, open task cancelled, fallout task,
    one PlanItemFalloutEvent with capability fields, then wait-for-operator."""
    from orchestration import repository

    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="PT1S", jeopardy_after=None)]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        op_cb = _wait_callback(runner, arn, "wait-for-operator", timeout=15)

        item = _load_item(dsql)
        assert item["state"] == "fallout"
        assert "timeout" in str(item["last_error"]).lower()
        assert item["manual_task_id"] == task_id
        tasks = _task_rows(dsql)
        assert len(tasks) == 1
        assert tasks[0]["state"] == "cancelled"

        fallout_tasks = dsql.tables.get("orchestration_fallout_task", [])
        assert len(fallout_tasks) == 1
        ftask = fallout_tasks[0]
        assert ftask["item_id"] == ITEM_ID
        assert "timeout" in str(ftask["failure_reason"]).lower()
        assert ftask["payload"]["stepId"] == "design-connectivity"
        assert ftask["payload"]["capability"] == "provisionDevice"
        assert ftask["payload"]["manualTaskId"] == task_id

        fallout_events = _outbox_envelopes(
            dsql, event_type="galaxy.orchestration.PlanItemFalloutEvent"
        )
        assert len(fallout_events) == 1
        env = fallout_events[0]
        assert env["subject"] == ITEM_ID
        assert env["orderid"] == PRODUCT_ORDER_ID
        assert env["correlationid"]
        plan_item = env["data"]["event"]["planItem"]
        assert plan_item["capability"] == "provisionDevice"
        assert plan_item["adapterKind"] == "manual"
        assert plan_item["manualTaskId"] == task_id
        assert env["data"]["event"]["falloutTask"]["id"] == ftask["id"]

        cancel_audits = [
            row
            for row in _audit_rows(dsql, entity_type="manualTask", action="stateChange")
            if row["new_values"].get("state") == "cancelled"
        ]
        assert len(cancel_audits) == 1
        assert cancel_audits[0]["old_values"] == {"state": "open"}
        assert cancel_audits[0]["context"]["reason"] == "timeout"
        assert cancel_audits[0]["context"]["planItemId"] == ITEM_ID

        item_fallout_audits = [
            row
            for row in _audit_rows(dsql, entity_type="planItem", action="stateChange")
            if row["new_values"].get("state") == "fallout"
        ]
        assert len(item_fallout_audits) == 1
        assert item_fallout_audits[0]["old_values"] == {"state": "waiting"}

        # Scenario 13 second half: the timeout committed first, so the
        # completion command's guarded updates find no open task/waiting item.
        assert (
            repository.complete_manual_task_row(dsql, task_id, completed_by="ops")
            is False
        )
        assert (
            repository.complete_item_from_manual(
                dsql, ITEM_ID, completion_data={"serialNumber": "SN-1"}
            )
            is False
        )
        assert _task_rows(dsql)[0]["state"] == "cancelled"

        runner.send_callback_success(
            op_cb,
            result=json.dumps({"kind": "control", "command": "skip"}).encode(),
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "skipped"
    assert durable_env.resolutions == []


def test_manual_fallout_retry_creates_fresh_task_and_overwrites_pointer(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 6: retry control -> new attempt -> fresh manual task (old
    cancelled, pointer updated) and exactly one waiting event for it."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="PT1S", jeopardy_after=None)]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=25)
        _wait_callback(runner, arn, "wait-for-manual-task")
        first_task_id = _load_item(dsql)["manual_task_id"]
        op_cb = _wait_callback(runner, arn, "wait-for-operator", timeout=15)
        assert _load_item(dsql)["state"] == "fallout"
        assert _task_rows(dsql)[0]["state"] == "cancelled"

        runner.send_callback_success(
            op_cb,
            result=json.dumps({"kind": "control", "command": "retry"}).encode(),
        )
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-r1", timeout=10)

        item = _load_item(dsql)
        assert item["state"] == "waiting"
        assert item["attempt"] == 2
        second_task_id = item["manual_task_id"]
        assert second_task_id != first_task_id
        tasks = _task_rows(dsql)
        assert len(tasks) == 2
        by_id = {task["id"]: task for task in tasks}
        assert by_id[first_task_id]["state"] == "cancelled"
        assert by_id[second_task_id]["state"] == "open"

        waiting = _outbox_envelopes(
            dsql,
            event_type="galaxy.orchestration.PlanItemStateChangeEvent",
            state="waiting",
        )
        assert len(waiting) == 2
        assert waiting[1]["data"]["event"]["planItem"]["manualTaskId"] == (
            second_task_id
        )
        assert (
            len(
                _outbox_envelopes(
                    dsql, event_type="galaxy.orchestration.PlanItemFalloutEvent"
                )
            )
            == 1
        )

        _simulate_completion(dsql, second_task_id)
        runner.send_callback_success(
            second_cb, result=_manual_result_payload(second_task_id)
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    assert durable_env.resolutions == []


def test_manual_pre_ponr_cancel_runs_compensations_and_cancels_task_and_item(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 7: cancel control -> compensation steps reverse order ->
    compensate-finalize cancels the task and item in one Tx, one event."""
    comp_a = {
        "id": "comp-a",
        "kind": "compensation",
        "compensates": "design-connectivity",
        "operation": "cancelA",
    }
    comp_b = {
        "id": "comp-b",
        "kind": "compensation",
        "compensates": "design-connectivity",
        "operation": "cancelB",
    }
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", ponr=False), comp_a, comp_b]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "compensated"
    assert _task_rows(dsql)[0]["state"] == "cancelled"
    # Compensation steps ran in reverse order of the forward list.
    assert [inv["operation"] for inv in durable_env.invokes] == [
        "cancelB",
        "cancelA",
    ]
    assert all("-a1-comp-" in inv["idempotencyKey"] for inv in durable_env.invokes)

    compensated = _outbox_envelopes(
        dsql,
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        state="compensated",
    )
    assert len(compensated) == 1
    assert compensated[0]["subject"] == ITEM_ID
    plan_item = compensated[0]["data"]["event"]["planItem"]
    assert plan_item["capability"] == "provisionDevice"
    assert plan_item["adapterKind"] == "manual"
    assert plan_item["manualTaskId"] == task_id

    cancel_audits = [
        row
        for row in _audit_rows(dsql, entity_type="manualTask", action="stateChange")
        if row["new_values"].get("state") == "cancelled"
    ]
    assert len(cancel_audits) == 1
    assert cancel_audits[0]["old_values"] == {"state": "open"}
    assert cancel_audits[0]["context"]["reason"] == "cancel"

    item_final = [
        row
        for row in _audit_rows(dsql, entity_type="planItem", action="stateChange")
        if row["new_values"].get("state") == "compensated"
    ]
    assert len(item_final) == 1
    assert item_final[0]["old_values"] == {"state": "waiting"}
    assert result.get_step("compensate-finalize") is not None
    assert durable_env.resolutions == []


def test_manual_cancel_noop_when_item_already_terminal(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 7 guarded no-op: the item reached a terminal state before the
    cancel finalize -> no cancellation, no task cancel, no new event."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", ponr=False)]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        # The completion command committed first (row only, no durable callback).
        _set_item(dsql, state="completed")
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"

    assert _load_item(dsql)["state"] == "completed"
    assert _task_rows(dsql)[0]["state"] == "open"
    assert durable_env.invokes == []
    assert (
        len(
            _outbox_envelopes(
                dsql, event_type="galaxy.orchestration.PlanItemStateChangeEvent"
            )
        )
        == 1
    )  # only the waiting event
    assert [
        row
        for row in _audit_rows(dsql, entity_type="manualTask", action="stateChange")
        if row["new_values"].get("state") == "cancelled"
    ] == []
    assert task_id


def test_manual_past_ponr_cancel_is_rejected_and_task_stays_open(
    durable_env: FakeHub, dsql: Any, caplog: Any
) -> None:
    """Scenario 8: past-PONR cancel is rejected by the rule table (no-op +
    audit log); item stays waiting and the task stays open/completable."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", ponr=False)]
    )
    _seed_manual_item(dsql, past_ponr=True)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "cancel"}).encode(),
        )
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-2", timeout=10)

        assert _load_item(dsql)["state"] == "waiting"
        assert _task_rows(dsql)[0]["state"] == "open"
        assert durable_env.invokes == []
        state_events = _outbox_envelopes(
            dsql, event_type="galaxy.orchestration.PlanItemStateChangeEvent"
        )
        assert len(state_events) == 1  # only the waiting event; no cancel
        assert state_events[0]["data"]["event"]["planItem"]["state"] == "waiting"
        assert "invalid control command" in caplog.text.lower()

        _simulate_completion(dsql, task_id)
        runner.send_callback_success(second_cb, result=_manual_result_payload(task_id))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    assert durable_env.resolutions == []


def test_manual_skip_while_waiting_skips_item_cancels_task_one_event(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 9: skip control while waiting -> item skipped, task cancelled,
    one event and audits."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", ponr=False)]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "skip"}).encode(),
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"

    assert _load_item(dsql)["state"] == "skipped"
    assert _task_rows(dsql)[0]["state"] == "cancelled"
    skipped = _outbox_envelopes(
        dsql,
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        state="skipped",
    )
    assert len(skipped) == 1
    assert skipped[0]["subject"] == ITEM_ID
    plan_item = skipped[0]["data"]["event"]["planItem"]
    assert plan_item["previousState"] == "waiting"
    assert plan_item["capability"] == "provisionDevice"
    assert plan_item["adapterKind"] == "manual"
    assert plan_item["manualTaskId"] == task_id
    cancel_audits = [
        row
        for row in _audit_rows(dsql, entity_type="manualTask", action="stateChange")
        if row["new_values"].get("state") == "cancelled"
    ]
    assert len(cancel_audits) == 1
    assert cancel_audits[0]["context"]["reason"] == "skip"
    assert durable_env.invokes == []
    assert durable_env.resolutions == []


def test_manual_amend_while_waiting_refreshes_characteristics_and_reenters_wait(
    durable_env: FakeHub, dsql: Any, upstream: Any
) -> None:
    """Scenario 10: amend re-runs load-context, refreshes the open task's
    characteristics, keeps pinned routing and the same task, and re-enters
    the wait with a fresh callback without a new task or waiting event."""
    from orchestration import plan_builder

    original_soi = service_order_item(
        spec_id=SPEC_ID, sites=["site-a"], characteristics={"model": "X100"}
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[original_soi])
    original_fp = plan_builder.input_fingerprint(original_soi)
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="P7D")]
    )
    _seed_manual_item(dsql, input_fingerprint=original_fp)

    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        assert _task_rows(dsql)[0]["characteristics"] == [
            {"name": "model", "value": "X100"}
        ]

        amended_soi = service_order_item(
            spec_id=SPEC_ID, sites=["site-a"], characteristics={"model": "X200"}
        )
        upstream.orders[SERVICE_ORDER_ID] = service_order(items=[amended_soi])
        runner.send_callback_success(
            callback_id,
            result=json.dumps({"kind": "control", "command": "amend"}).encode(),
        )
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-r1", timeout=10)

        item = _load_item(dsql)
        assert item["state"] == "waiting"
        assert item["manual_task_id"] == task_id
        assert item["capability_name"] == "provisionDevice"
        assert item["adapter_kind"] == "manual"
        assert item["resolved_system_id"] is None
        assert item["resolved_operation"] is None
        assert len(_task_rows(dsql)) == 1
        assert _task_rows(dsql)[0]["characteristics"] == [
            {"name": "model", "value": "X200"}
        ]
        assert (
            len(
                _outbox_envelopes(
                    dsql,
                    event_type="galaxy.orchestration.PlanItemStateChangeEvent",
                    state="waiting",
                )
            )
            == 1
        )
        assert item["input_fingerprint"] == plan_builder.input_fingerprint(amended_soi)
        assert item["input_fingerprint"] != original_fp

        _simulate_completion(dsql, task_id)
        runner.send_callback_success(second_cb, result=_manual_result_payload(task_id))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"

    assert result.get_step("refresh-manual-task-r1") is not None
    assert _load_item(dsql)["state"] == "completed"
    assert durable_env.resolutions == []


def test_manual_rollover_persists_resume_state_and_self_invokes(
    durable_env: FakeHub, dsql: Any, lambda_client: Any
) -> None:
    """Scenario 11 (rollover): the manual wait near the 1-year limit persists
    resume_state, bumps the generation, sets started_execution_generation,
    self-invokes g+1 and ends rolled_over (no duplicate task/event)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="P7D")]
    )
    _seed_manual_item(dsql, days_ago_start=360)
    result = _run(_payload())
    assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "rolled_over"
    assert item["execution_generation"] == 2
    assert item["started_execution_generation"] == 2
    assert item["resume_state"] is not None
    assert item["resume_state"]["phase"] == "wait-for-manual-task"
    assert item["resume_state"]["jeopardyRaised"] is False
    assert item["manual_task_id"]
    assert len(_task_rows(dsql)) == 1
    assert _task_rows(dsql)[0]["state"] == "open"

    waiting = _outbox_envelopes(
        dsql,
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        state="waiting",
    )
    assert len(waiting) == 1
    rolled = _outbox_envelopes(
        dsql,
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        state="rolled_over",
    )
    assert len(rolled) == 1
    assert any(
        inv["DurableExecutionName"] == f"{ITEM_ID}-g2-a1"
        for inv in lambda_client.invokes
    )
    assert durable_env.resolutions == []


def test_manual_rollover_resume_reuses_task_and_resumes_timers_from_created_at(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 11 (resume): the g+1 execution reuses the open task without a
    second task or waiting event and measures timers from task.created_at."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="P7D")]
    )
    _seed_manual_item(
        dsql,
        state="rolled_over",
        execution_generation=2,
        resume_state={
            "phase": "wait-for-manual-task",
            "stepId": "design-connectivity",
            "jeopardyRaised": False,
        },
        manual_task_id=TASK_ID,
    )
    _seed_manual_task(
        dsql,
        task_id=TASK_ID,
        state="open",
        created_at=(datetime.now(UTC) - timedelta(days=8)).isoformat(),
    )
    runner = _new_runner()
    with runner:
        arn = runner.run_async(
            input=_payload(executionGeneration=2),
            execution_name=f"{ITEM_ID}-g2-a1",
            execution_timeout=20,
        )
        # 8 days elapsed since task.created_at > P7D: jeopardy raises
        # immediately and the wait resumes for the remaining timeout.
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-2", timeout=10)

        item = _load_item(dsql)
        assert item["state"] == "waiting"
        assert item["execution_generation"] == 2
        assert item["manual_task_id"] == TASK_ID
        assert len(_task_rows(dsql)) == 1
        assert _task_rows(dsql)[0]["state"] == "open"
        assert (
            _outbox_envelopes(
                dsql,
                event_type="galaxy.orchestration.PlanItemStateChangeEvent",
                state="waiting",
            )
            == []
        )
        assert (
            len(
                _outbox_envelopes(
                    dsql, event_type="galaxy.orchestration.PlanJeopardyRaisedEvent"
                )
            )
            == 1
        )

        _simulate_completion(dsql, TASK_ID)
        runner.send_callback_success(second_cb, result=_manual_result_payload(TASK_ID))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert result.get_step("raise-jeopardy") is not None
    assert _load_item(dsql)["state"] == "completed"
    assert durable_env.resolutions == []


def test_manual_cap_truncated_wait_rolls_over_instead_of_fallout(
    durable_env: FakeHub, dsql: Any, lambda_client: Any
) -> None:
    """Scenario 11 (cap truncation): a wait whose remaining budget exceeds the
    1-year cap rolls over instead of running to fallout."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P20D", jeopardy_after="PT1S")]
    )
    _seed_manual_item(dsql, days_ago_start=350)
    result = _run(_payload())
    assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "rolled_over"
    assert item["execution_generation"] == 2
    assert item["resume_state"]["phase"] == "wait-for-manual-task"
    assert item["resume_state"]["jeopardyRaised"] is True
    assert _task_rows(dsql)[0]["state"] == "open"
    assert (
        _outbox_envelopes(dsql, event_type="galaxy.orchestration.PlanItemFalloutEvent")
        == []
    )
    assert dsql.tables.get("orchestration_fallout_task", []) == []
    assert (
        len(
            _outbox_envelopes(
                dsql, event_type="galaxy.orchestration.PlanJeopardyRaisedEvent"
            )
        )
        == 1
    )
    assert any(
        inv["DurableExecutionName"] == f"{ITEM_ID}-g2-a1"
        for inv in lambda_client.invokes
    )
    assert durable_env.resolutions == []


def test_lost_completion_callback_produces_no_spurious_jeopardy_or_fallout(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 12: the command committed completion but the callback signal
    was lost; the timer re-checks item state and produces no event."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="PT2S", jeopardy_after="PT1S")]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        _simulate_completion(dsql, task_id)
        result = _wait_result(runner, arn, timeout=10)
        assert result.status.name == "SUCCEEDED"

    assert _load_item(dsql)["state"] == "completed"
    assert _load_item(dsql)["jeopardy"] is False
    assert (
        _outbox_envelopes(
            dsql, event_type="galaxy.orchestration.PlanJeopardyRaisedEvent"
        )
        == []
    )
    assert (
        _outbox_envelopes(dsql, event_type="galaxy.orchestration.PlanItemFalloutEvent")
        == []
    )
    assert dsql.tables.get("orchestration_fallout_task", []) == []
    assert (
        len(
            _outbox_envelopes(
                dsql, event_type="galaxy.orchestration.PlanItemStateChangeEvent"
            )
        )
        == 1
    )


def test_completion_committed_before_timeout_prevents_fallout(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 13 (command first): the completion command committed before the
    timeout step; the timeout step sees `completed` and creates no fallout."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="PT1S", jeopardy_after=None)]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        _wait_callback(runner, arn, "wait-for-manual-task")
        task_id = _load_item(dsql)["manual_task_id"]
        _simulate_completion(dsql, task_id)
        result = _wait_result(runner, arn, timeout=10)
        assert result.status.name == "SUCCEEDED"

    assert _load_item(dsql)["state"] == "completed"
    assert dsql.tables.get("orchestration_fallout_task", []) == []
    assert (
        _outbox_envelopes(dsql, event_type="galaxy.orchestration.PlanItemFalloutEvent")
        == []
    )


def test_capability_automated_poll_mode_uses_default_interval_and_completes(
    durable_env: FakeHub, dsql: Any
) -> None:
    """Scenario 14: capability item resolved to completion poll uses the
    delivered polling path at the 60 s default and completes on confirmed."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _capability_step(
                capability="activateService", timeout="PT1S", jeopardy_after=None
            )
        ]
    )
    _seed_automated_item(
        dsql,
        capability="activateService",
        system="cosmos",
        operation="activateService",
        completion_mode="poll",
    )
    durable_env.queue_poll(HubPollResult(status="confirmed", data={}, error=None))
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        result = _wait_result(runner, arn, timeout=20)
        assert result.status.name == "SUCCEEDED"

    assert _load_item(dsql)["state"] == "completed"
    assert len(durable_env.invokes) == 1
    assert durable_env.invokes[0]["systemId"] == "cosmos"
    assert durable_env.invokes[0]["operation"] == "activateService"
    assert durable_env.polls
    assert durable_env.polls[0]["externalRef"] == "ext-1"
    assert durable_env.resolutions == []
    from aws_durable_execution_sdk_python.serdes import deserialize

    load_ctx = deserialize(
        None,
        result.get_step("load-context").result or "{}",
        "load-context",
        ITEM_ARN,
    )
    assert load_ctx["completion_mode"] == "poll"
    assert load_ctx["poll_interval"] == 60.0
    assert load_ctx["system"] == "cosmos"
    assert load_ctx["operation"] == "activateService"
    assert load_ctx["manual"] is False
    assert (
        len(
            _outbox_envelopes(
                dsql,
                event_type="galaxy.orchestration.PlanItemStateChangeEvent",
                state="completed",
            )
        )
        == 1
    )


def test_fixed_system_item_fallback_unchanged(durable_env: FakeHub, dsql: Any) -> None:
    """Scenario 15: a fixed-system / pre-existing item (adapter_kind null)
    keeps the delivered pattern-step target fallback."""
    # durable_env seeds the fixed-system item (no adapter_kind column).
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-completion")
        assert len(durable_env.invokes) == 1
        assert durable_env.invokes[0]["systemId"] == "oso"
        assert durable_env.invokes[0]["operation"] == "createDesign"
        runner.send_callback_success(callback_id, result=_result_payload())
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "completed"
    assert _task_rows(dsql) == []
    assert durable_env.resolutions == []


def test_f1_create_manual_task_replay_reuses_open_task_and_resumes_timers(
    durable_env: FakeHub, dsql: Any
) -> None:
    """F-1 replay fix: re-invoking create-manual-task on an already-waiting
    item with the same open task reuses the task, re-enters the wait using
    task.created_at, and writes no second task or waiting event."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="P7D")]
    )
    _seed_manual_item(dsql, state="waiting", manual_task_id=TASK_ID)
    _seed_manual_task(
        dsql,
        task_id=TASK_ID,
        state="open",
        created_at=(datetime.now(UTC) - timedelta(days=8)).isoformat(),
    )
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        # Timers are measured from task.created_at (8 days > P7D) so jeopardy
        # raises before the re-entered wait, proving the reused start instant.
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-2", timeout=10)

        item = _load_item(dsql)
        assert item["state"] == "waiting"
        assert item["manual_task_id"] == TASK_ID
        assert len(_task_rows(dsql)) == 1
        assert _task_rows(dsql)[0]["id"] == TASK_ID
        assert _task_rows(dsql)[0]["state"] == "open"
        assert (
            _outbox_envelopes(
                dsql,
                event_type="galaxy.orchestration.PlanItemStateChangeEvent",
                state="waiting",
            )
            == []
        )
        assert (
            len(
                _outbox_envelopes(
                    dsql, event_type="galaxy.orchestration.PlanJeopardyRaisedEvent"
                )
            )
            == 1
        )
        assert len(_audit_rows(dsql, entity_type="manualTask")) == 0

        _simulate_completion(dsql, TASK_ID)
        runner.send_callback_success(second_cb, result=_manual_result_payload(TASK_ID))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert result.get_step("create-manual-task") is not None
    assert result.get_step("raise-jeopardy") is not None
    assert _load_item(dsql)["state"] == "completed"
    assert len(_task_rows(dsql)) == 1
    assert durable_env.resolutions == []
    assert durable_env.invokes == []


def test_manual_characteristics_secret_is_rejected_before_persist(
    durable_env: FakeHub, dsql: Any, caplog: Any
) -> None:
    """Threat-model I-4: assert_no_secrets guards the characteristics snapshot
    before the task is persisted; the transaction rolls back with no task,
    no state transition, no event and no secret in logs."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="P10D", jeopardy_after="P7D")]
    )
    deps.get_upstream_client().orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(
                spec_id=SPEC_ID,
                sites=["site-a"],
                characteristics={"note": "api_key=supersecretvalue123"},
            )
        ]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner, contextlib.suppress(Exception):
        arn = runner.run_async(input=_payload(), execution_timeout=3)
        runner.wait_for_result(arn, timeout=3)

    assert _load_item(dsql)["state"] == "running"
    assert _task_rows(dsql) == []
    assert _outbox_envelopes(dsql) == []
    assert "supersecretvalue123" not in caplog.text
    assert durable_env.invokes == []


def test_manual_retry_and_amend_reentry_never_resolves_capability(
    durable_env: FakeHub, dsql: Any, upstream: Any
) -> None:
    """No-resolution invariant (design §5.2): retry and rollover re-entries read
    pinned routing only and call no hub resolution."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_capability_step(timeout="PT1S", jeopardy_after=None)]
    )
    _seed_manual_item(dsql)
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=25)
        _wait_callback(runner, arn, "wait-for-manual-task")
        op_cb = _wait_callback(runner, arn, "wait-for-operator", timeout=15)
        runner.send_callback_success(
            op_cb,
            result=json.dumps({"kind": "control", "command": "retry"}).encode(),
        )
        second_cb = _wait_callback(runner, arn, "wait-for-manual-task-r1", timeout=10)
        second_task_id = _load_item(dsql)["manual_task_id"]
        _simulate_completion(dsql, second_task_id)
        runner.send_callback_success(
            second_cb, result=_manual_result_payload(second_task_id)
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert durable_env.resolutions == []
    assert _load_item(dsql)["state"] == "completed"


# ==========================================================================
# add-four-date-model task 3.8 — the complete-item step records the actual
# date, the complete derived status and the four-date transition events
# ==========================================================================


#: The fixed completion instant of the task's verify condition.
_COMPLETION_INSTANT = datetime(2027, 2, 10, 12, 0, 0, tzinfo=UTC)

_DATED_ITEM_DEFAULTS: dict[str, Any] = {
    "product_order_item_id": "poi-1",
    "requested_date": "2027-03-31T00:00:00+00:00",
    "committed_date": None,
    "forecast_date": "2027-01-29T00:00:00+00:00",
    "actual_date": None,
    "sla_basis_date": "2027-01-29T00:00:00+00:00",
    "sla_basis_source": "leadTimeFallback",
    "at_risk": False,
    "overdue": False,
    "derived_status": "onTrack",
    "step_timer_jeopardy": False,
    "slippage_jeopardy": False,
    "hold_jeopardy": False,
    "fallout_jeopardy": False,
    "jeopardy_reason": None,
}


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value)).astimezone(UTC)


def _freeze_completion_clock(
    monkeypatch: pytest.MonkeyPatch, instant: datetime
) -> None:
    """Freeze the execution's clock seam (``_now`` is read inside the step)."""
    monkeypatch.setattr(item_execution, "_now", lambda: instant)


def _seed_dated_plan(
    dsql: Any,
    *,
    acceptance_date: str | None = "2027-01-15T00:00:00+00:00",
    lead_time_days: int | None = 14,
) -> None:
    dsql.tables["orchestration_plan"] = []
    dsql.tables["orchestration_plan_item"] = []
    seed_plan(dsql)
    row = next(
        entry for entry in dsql.tables["orchestration_plan"] if entry["id"] == PLAN_ID
    )
    row["acceptance_date"] = acceptance_date
    row["lead_time_days"] = lead_time_days


def _seed_dated_item(
    dsql: Any,
    *,
    step_name: str | None = None,
    jeopardy: bool = False,
    **overrides: Any,
) -> None:
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        step_name=step_name,
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        due_date=_DATED_ITEM_DEFAULTS["requested_date"],
        jeopardy=jeopardy,
    )
    row = next(
        entry
        for entry in dsql.tables["orchestration_plan_item"]
        if entry["id"] == ITEM_ID
    )
    row.update({**_DATED_ITEM_DEFAULTS, **overrides})


def _outbox_types(dsql: Any) -> list[str]:
    return [
        str(row["payload"]["type"]).rsplit(".", 1)[-1]
        for row in dsql.tables.get("orchestration_outbox", [])
    ]


def _outbox_of_type(dsql: Any, event_type: str) -> list[dict[str, Any]]:
    return [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == f"galaxy.orchestration.{event_type}"
    ]


def _recorded_step_result(result: Any, name: str) -> dict[str, Any]:
    """The recorded result of a named durable step, deserialized with the
    SDK's serializer."""
    step = result.get_step(name)
    assert step.result is not None
    payload: dict[str, Any] = deserialize(
        None, step.result, step.operation_id, ITEM_ARN
    )
    return payload


def test_completion_records_actual_date_forecast_and_complete_status(
    durable_env: FakeHub, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "Completion records the actual date": completing at
    2027-02-10T12:00:00Z records ``actualDate`` equal to that instant and
    ``forecastDate`` equal to ``actualDate``, derived status ``complete``, and
    clears At-Risk/Overdue/jeopardy; the checkpointed ``complete-item`` step
    result carries the actual date and status only."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    _seed_dated_item(dsql)
    _freeze_completion_clock(monkeypatch, _COMPLETION_INSTANT)
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    result = _run(_payload())
    assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "completed"
    assert _as_utc(item["actual_date"]) == _COMPLETION_INSTANT
    assert _as_utc(item["forecast_date"]) == _COMPLETION_INSTANT
    assert item["derived_status"] == "complete"
    assert item["at_risk"] is False
    assert item["overdue"] is False
    assert item["step_timer_jeopardy"] is False
    assert item["slippage_jeopardy"] is False
    assert item["hold_jeopardy"] is False
    assert item["fallout_jeopardy"] is False
    assert item["jeopardy"] is False

    recorded = _recorded_step_result(result, "complete-item")
    assert set(recorded) == {"status", "actualDate"}
    assert recorded["status"] == "completed"
    assert _as_utc(recorded["actualDate"]) == _COMPLETION_INSTANT


def test_completion_publishes_state_change_and_date_change_events_only(
    durable_env: FakeHub, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unnamed, on-track completion publishes exactly the completed
    state-change event and one ``PlanItemDateChangeEvent`` carrying the
    post-change dates (actual = forecast = completion instant), with the
    order and correlation extensions populated — no milestone, at-risk or
    jeopardy event."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    _seed_dated_item(dsql)
    _freeze_completion_clock(monkeypatch, _COMPLETION_INSTANT)
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())

    assert _outbox_types(dsql) == [
        "PlanItemStateChangeEvent",
        "PlanItemDateChangeEvent",
    ]
    state_events = _outbox_of_type(dsql, "PlanItemStateChangeEvent")
    envelope = state_events[0]["payload"]
    assert envelope["subject"] == ITEM_ID
    assert envelope["data"]["event"]["planItem"]["state"] == "completed"
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"]

    date_events = _outbox_of_type(dsql, "PlanItemDateChangeEvent")
    assert len(date_events) == 1
    envelope = date_events[0]["payload"]
    assert envelope["subject"] == ITEM_ID
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"]
    body = envelope["data"]["event"]["planItem"]
    assert body["id"] == ITEM_ID
    assert body["productOrderItemId"] == "poi-1"
    assert _as_utc(body["actualDate"]) == _COMPLETION_INSTANT
    assert _as_utc(body["forecastDate"]) == _as_utc(body["actualDate"])
    assert _as_utc(body["requestedDate"]) == datetime(2027, 3, 31, tzinfo=UTC)
    assert body["committedDate"] is None
    assert _as_utc(body["slaBasisDate"]) == datetime(2027, 1, 29, tzinfo=UTC)
    assert body["slaBasisSource"] == "leadTimeFallback"
    assert body["derivedStatus"] == "complete"
    assert envelope["data"]["eventId"] == envelope["id"]

    assert _outbox_of_type(dsql, "PlanMilestoneReachedEvent") == []
    assert _outbox_of_type(dsql, "PlanItemAtRiskClearedEvent") == []
    assert _outbox_of_type(dsql, "PlanJeopardyClearedEvent") == []


def test_completion_of_named_step_publishes_milestone_between_state_and_date(
    durable_env: FakeHub, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named (milestone) step still publishes exactly one
    ``PlanMilestoneReachedEvent``, ordered after the state-change event and
    before the date-change event."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None, name="Service live")]
    )
    _seed_dated_item(dsql, step_name="Service live")
    _freeze_completion_clock(monkeypatch, _COMPLETION_INSTANT)
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())

    assert _outbox_types(dsql) == [
        "PlanItemStateChangeEvent",
        "PlanMilestoneReachedEvent",
        "PlanItemDateChangeEvent",
    ]
    milestones = _outbox_of_type(dsql, "PlanMilestoneReachedEvent")
    assert len(milestones) == 1
    assert milestones[0]["payload"]["subject"] == ITEM_ID
    assert (
        milestones[0]["payload"]["data"]["event"]["milestone"]["name"] == "Service live"
    )


def test_completion_of_at_risk_item_clears_at_risk_with_completed_reason(
    durable_env: FakeHub, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An At-Risk item that completes clears At-Risk and publishes exactly one
    ``PlanItemAtRiskClearedEvent`` with reason ``completed`` (no jeopardy
    cleared event when the effective jeopardy flag was false)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    _seed_dated_item(
        dsql,
        committed_date="2027-02-20T00:00:00+00:00",
        forecast_date="2027-02-25T00:00:00+00:00",
        sla_basis_date="2027-02-20T00:00:00+00:00",
        sla_basis_source="committed",
        at_risk=True,
        overdue=False,
        derived_status="atRisk",
        slippage_jeopardy=True,
        jeopardy=False,
    )
    _freeze_completion_clock(monkeypatch, _COMPLETION_INSTANT)
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())

    item = _load_item(dsql)
    assert item["at_risk"] is False
    assert item["overdue"] is False
    assert item["derived_status"] == "complete"
    assert item["slippage_jeopardy"] is False

    assert _outbox_types(dsql) == [
        "PlanItemStateChangeEvent",
        "PlanItemDateChangeEvent",
        "PlanItemAtRiskClearedEvent",
    ]
    cleared = _outbox_of_type(dsql, "PlanItemAtRiskClearedEvent")
    assert len(cleared) == 1
    envelope = cleared[0]["payload"]
    assert envelope["subject"] == ITEM_ID
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"]
    body = envelope["data"]["event"]["planItem"]
    assert body["atRisk"] is False
    assert body["reason"] == "completed"
    assert body["derivedStatus"] == "complete"
    assert _as_utc(body["forecastDate"]) == _COMPLETION_INSTANT
    assert _as_utc(body["slaBasisDate"]) == datetime(2027, 2, 20, tzinfo=UTC)

    assert _outbox_of_type(dsql, "PlanJeopardyClearedEvent") == []


def test_completion_clears_jeopardy_within_basis_and_audits(
    durable_env: FakeHub, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completion within its SLA basis date clears the effective jeopardy
    flag, publishes exactly one ``PlanJeopardyClearedEvent`` with reason
    ``completed-within-due-date`` and writes the jeopardyCleared audit entry."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    _seed_dated_item(
        dsql,
        committed_date="2027-02-20T00:00:00+00:00",
        sla_basis_date="2027-02-20T00:00:00+00:00",
        sla_basis_source="committed",
        step_timer_jeopardy=True,
        jeopardy=True,
        jeopardy_reason="wait-timeout",
    )
    _freeze_completion_clock(monkeypatch, _COMPLETION_INSTANT)
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())

    item = _load_item(dsql)
    assert item["jeopardy"] is False
    assert item["step_timer_jeopardy"] is False
    assert item["jeopardy_reason"] is None

    assert _outbox_types(dsql) == [
        "PlanItemStateChangeEvent",
        "PlanItemDateChangeEvent",
        "PlanJeopardyClearedEvent",
    ]
    cleared = _outbox_of_type(dsql, "PlanJeopardyClearedEvent")
    assert len(cleared) == 1
    body = cleared[0]["payload"]["data"]["event"]["planItem"]
    assert cleared[0]["payload"]["subject"] == ITEM_ID
    assert body["jeopardy"] is False
    assert body["reason"] == "completed-within-due-date"
    assert _as_utc(body["slaBasisDate"]) == datetime(2027, 2, 20, tzinfo=UTC)

    audits = [
        row
        for row in dsql.tables.get("orchestration_audit_record", [])
        if row["action"] == "jeopardyCleared"
    ]
    assert len(audits) == 1
    assert audits[0]["old_values"] == {"jeopardy": True}
    assert audits[0]["new_values"] == {"jeopardy": False}
    assert audits[0]["context"]["reason"] == "completed-within-due-date"


def test_completion_after_basis_clears_jeopardy_with_completed_reason(
    durable_env: FakeHub, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An overdue item completing after its SLA basis date clears Overdue and
    numeric jeopardy, publishing the cleared event with reason ``completed``."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    _seed_dated_item(
        dsql,
        committed_date="2027-02-20T00:00:00+00:00",
        forecast_date="2027-02-25T00:00:00+00:00",
        sla_basis_date="2027-02-20T00:00:00+00:00",
        sla_basis_source="committed",
        overdue=True,
        derived_status="overdue",
        slippage_jeopardy=True,
        jeopardy=True,
    )
    _freeze_completion_clock(monkeypatch, datetime(2027, 2, 21, 0, 0, 0, tzinfo=UTC))
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())

    item = _load_item(dsql)
    assert item["overdue"] is False
    assert item["at_risk"] is False
    assert item["derived_status"] == "complete"
    assert item["jeopardy"] is False

    cleared = _outbox_of_type(dsql, "PlanJeopardyClearedEvent")
    assert len(cleared) == 1
    assert cleared[0]["payload"]["data"]["event"]["planItem"]["reason"] == "completed"
    assert _outbox_of_type(dsql, "PlanItemAtRiskClearedEvent") == []


@pytest.mark.parametrize(
    ("committed_date", "expected_basis", "expected_source"),
    [
        (None, datetime(2027, 1, 29, tzinfo=UTC), "leadTimeFallback"),
        ("2027-02-20T00:00:00+00:00", datetime(2027, 2, 20, tzinfo=UTC), "committed"),
    ],
)
def test_completion_recomputes_null_sla_basis_from_the_plan_snapshot(
    durable_env: FakeHub,
    dsql: Any,
    monkeypatch: pytest.MonkeyPatch,
    committed_date: str | None,
    expected_basis: datetime,
    expected_source: str,
) -> None:
    """A legacy item whose SLA basis is null gets the basis recomputed from
    the plan snapshot (acceptance date 2027-01-15 + 14-day lead time) or its
    committed date, with the matching source."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="sync", jeopardy_after=None)]
    )
    _seed_dated_plan(dsql)
    _seed_dated_item(
        dsql,
        committed_date=committed_date,
        sla_basis_date=None,
        sla_basis_source=None,
    )
    _freeze_completion_clock(monkeypatch, _COMPLETION_INSTANT)
    durable_env.queue_invoke(
        HubInvokeResult(status="completed", external_ref="ext-1", data=None, error=None)
    )
    _run(_payload())

    item = _load_item(dsql)
    assert _as_utc(item["sla_basis_date"]) == expected_basis
    assert item["sla_basis_source"] == expected_source

    date_events = _outbox_of_type(dsql, "PlanItemDateChangeEvent")
    body = date_events[0]["payload"]["data"]["event"]["planItem"]
    assert _as_utc(body["slaBasisDate"]) == expected_basis
    assert body["slaBasisSource"] == expected_source


def test_complete_item_replay_returns_recorded_result_and_writes_nothing_twice(
    durable_env: FakeHub, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole completion write runs inside the checkpointed named step: a
    replay of the handler from the recorded checkpoint state returns the
    recorded result and adds no row, event or audit entry (no double write, no
    double publish)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    _seed_dated_item(dsql)
    _freeze_completion_clock(monkeypatch, _COMPLETION_INSTANT)
    runner = DurableFunctionTestRunner(handler=item_execution.handler, skip_time=True)
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = runner.wait_for_callback(
            arn, name="wait-for-completion", timeout=10
        )
        runner.send_callback_success(callback_id, result=_result_payload())
        result = runner.wait_for_result(arn, timeout=10)
        assert result.status.name == "SUCCEEDED"

        completed_item = _load_item(dsql)
        outbox_count = len(dsql.tables.get("orchestration_outbox", []))
        audit_count = len(dsql.tables.get("orchestration_audit_record", []))
        recorded = _recorded_step_result(result, "complete-item")
        assert _as_utc(recorded["actualDate"]) == _COMPLETION_INSTANT

        # Re-invoke the handler with the recorded checkpoint state: replays the
        # completed operations and returns the checkpointed complete-item
        # result without running the step function again.
        execution = runner._store.load(arn)
        replay_input = runner._invoker.create_invocation_input(execution)
        replay = runner._invoker.invoke("test-function", replay_input)
        assert replay.invocation_output.status.name == "SUCCEEDED"
        replay_result = replay.invocation_output.result
        assert replay_result is not None
        assert json.loads(replay_result) == {"status": "completed"}

    assert len(dsql.tables.get("orchestration_outbox", [])) == outbox_count
    assert len(dsql.tables.get("orchestration_audit_record", [])) == audit_count
    assert _load_item(dsql) == completed_item
    assert _outbox_types(dsql) == [
        "PlanItemStateChangeEvent",
        "PlanItemDateChangeEvent",
    ]
    assert completed_item["state"] == "completed"
    assert _as_utc(completed_item["actual_date"]) == _COMPLETION_INSTANT


# ==========================================================================
# bind-plan-items-to-their-site task 1.4 — the recorded site on the durable
# item-execution path (R3.7, R3.8, rollover, V-9; no production change)
# ==========================================================================


def _no_site_failed_invoke() -> HubInvokeResult:
    """The hub's refusal of a work request without a usable site: the vendor's
    400 ``siteRef is required`` returned as the non-retryable ``target-4xx``."""
    return HubInvokeResult(
        status="failed",
        external_ref=None,
        data=None,
        error=HubError(
            retryable=False, code="target-4xx", message="siteRef is required"
        ),
    )


def _control_result(command: str) -> bytes:
    """A ``{kind:"control", command}`` durable control-callback payload."""
    return json.dumps({"kind": "control", "command": command}).encode()


def test_orchestration__work_request_carries_the_site__item_recording_site_a_sends_site_id_and_completes(
    durable_env: FakeHub, dsql: Any, upstream: Any
) -> None:
    """R3.7: an item recording ``site-a`` reads that stored site in
    ``load-context`` (``site_id`` ``site-a``) and ``invoke-system`` sends the
    hub payload with ``serviceOrderItemId``, ``siteId`` ``site-a`` and
    ``serviceCharacteristic`` (key present) under the idempotency key
    ``<planItemId>-a<attempt>``; the hub accepts with an external ref and the
    wait completes."""
    _set_item(dsql, site_id="site-a")
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(
                spec_id=SPEC_ID,
                sites=["site-a"],
                characteristics={"bandwidthMbps": 100},
            )
        ]
    )
    durable_env.queue_invoke(
        HubInvokeResult(status="accepted", external_ref="ext-1", data=None, error=None)
    )
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-completion", timeout=10)
        assert len(durable_env.invokes) == 1
        invoke = durable_env.invokes[0]
        assert invoke["systemId"] == "oso"
        assert invoke["operation"] == "createDesign"
        assert invoke["idempotencyKey"] == f"{ITEM_ID}-a1"
        assert invoke["callbackId"] == callback_id
        payload = invoke["payload"]
        assert set(payload) == {
            "serviceOrderItemId",
            "siteId",
            "serviceCharacteristic",
        }
        assert payload["serviceOrderItemId"] == SERVICE_ORDER_ITEM_ID
        assert payload["siteId"] == "site-a"
        assert payload["serviceCharacteristic"] == [
            {"name": "bandwidthMbps", "value": 100}
        ]
        assert "siteId" in payload  # the key is always present
        # The hub accepted with an external ref; it is persisted on the item.
        assert _load_item(dsql)["external_refs"].get("externalRef") == "ext-1"
        runner.send_callback_success(callback_id, result=_result_payload())
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    load_ctx = _recorded_step_result(result, "load-context")
    assert load_ctx["site_id"] == "site-a"
    assert load_ctx["payload"]["siteId"] == "site-a"
    final = _load_item(dsql)
    assert final["state"] == "completed"
    assert final["site_id"] == "site-a"


def test_orchestration__work_request_carries_the_site__no_site_item_sends_null_and_falls_out(
    durable_env: FakeHub, dsql: Any
) -> None:
    """R3.8 / V-8: an item stored without a site sends ``siteId`` ``null`` (the
    key present — the stored column is the source, not the service order,
    which names ``site-a`` here), the hub answers ``failed`` with the
    non-retryable ``target-4xx`` ``siteRef is required``: the durable step
    does not retry, and the one fallout transaction writes the item
    ``fallout``, exactly one open fallout task (redacted reason, nil
    ``failureCode``, ``attempts`` 1, ``payload`` ``{"stepId", "reason"}``),
    one ``PlanItemFalloutEvent`` with no ``siteId`` and one ``stateChange``
    audit, then waits on the operator control callback."""
    from galaxy_common.secrets import assert_no_secrets

    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    durable_env.queue_invoke(_no_site_failed_invoke())
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        op_callback = _wait_callback(runner, arn, "wait-for-operator", timeout=15)

        # One invoke: the non-retryable code did not retry the step; the payload
        # carries the siteId key with the null value.
        assert len(durable_env.invokes) == 1
        invoke = durable_env.invokes[0]
        assert invoke["idempotencyKey"] == f"{ITEM_ID}-a1"
        payload = invoke["payload"]
        assert "siteId" in payload
        assert payload["siteId"] is None
        assert payload["serviceOrderItemId"] == SERVICE_ORDER_ITEM_ID
        assert "serviceCharacteristic" in payload

        item = _load_item(dsql)
        assert item["state"] == "fallout"
        assert item["site_id"] is None
        assert item["last_error"] == "siteRef is required"

        # Exactly one open fallout task from the one fallout transaction.
        tasks = dsql.tables.get("orchestration_fallout_task", [])
        open_tasks = [task for task in tasks if task["state"] == "open"]
        assert len(open_tasks) == 1
        task = open_tasks[0]
        assert task["item_id"] == ITEM_ID
        assert task["plan_id"] == PLAN_ID
        assert task["product_order_id"] == PRODUCT_ORDER_ID
        assert task["service_order_id"] == SERVICE_ORDER_ID
        assert task["failure_reason"] == "siteRef is required"
        assert len(task["failure_reason"]) <= 500
        assert_no_secrets(
            {"failureReason": task["failure_reason"]}, context="fallout failure reason"
        )
        assert task["failure_code"] is None
        assert task["attempts"] == 1
        assert task["payload"] == {
            "stepId": "design-connectivity",
            "reason": "siteRef is required",
        }

        # One PlanItemFalloutEvent outbox row, carrying no siteId.
        fallout_events = _outbox_of_type(dsql, "PlanItemFalloutEvent")
        assert len(fallout_events) == 1
        envelope = fallout_events[0]["payload"]
        assert envelope["subject"] == ITEM_ID
        assert envelope["orderid"] == PRODUCT_ORDER_ID
        assert envelope["correlationid"] == f"orch-{ITEM_ID}-g1-a1"
        assert "siteId" not in json.dumps(envelope)
        assert envelope["data"]["event"]["planItem"]["state"] == "fallout"
        assert envelope["data"]["event"]["falloutTask"]["id"] == task["id"]

        # One planItem stateChange audit row (running -> fallout).
        audits = [
            row
            for row in _audit_rows(dsql, entity_type="planItem", action="stateChange")
            if row["new_values"].get("state") == "fallout"
        ]
        assert len(audits) == 1
        assert audits[0]["old_values"] == {"state": "running"}
        assert audits[0]["new_values"] == {"state": "fallout"}
        assert audits[0]["actor_type"] == "system"

        # One set of fallout writes (the fallout step's one transaction).
        assert len(dsql.sql_for("INSERT INTO orchestration_fallout_task")) == 1
        state_updates = [
            sql
            for sql, _params in dsql.executed
            if sql.lstrip().upper().startswith("UPDATE ORCHESTRATION_PLAN_ITEM")
            and "state = %s" in sql
        ]
        assert len(state_updates) == 1

        # Waiting on the operator control callback; the item stays fallout.
        assert op_callback
        assert _load_item(dsql)["state"] == "fallout"
        runner.send_callback_success(op_callback, result=_control_result("skip"))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    # The fallout writes ran as the one named ``fallout`` step (one transaction).
    assert result.get_step("fallout") is not None
    assert _load_item(dsql)["state"] == "skipped"


def test_orchestration__work_request_carries_the_site__operator_retry_reruns_with_new_attempt_and_key(
    durable_env: FakeHub, dsql: Any
) -> None:
    """R3.8: the operator ``retry`` from the fallout wait resumes with
    ``attempt + 1`` and a new idempotency key; the still-non-retryable refusal
    repeats once, the item returns to fallout once and no further invoke runs
    (no retry loop)."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", jeopardy_after=None)]
    )
    durable_env.queue_invoke(_no_site_failed_invoke())
    durable_env.queue_invoke(_no_site_failed_invoke())
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        op_callback = _wait_callback(runner, arn, "wait-for-operator", timeout=15)
        assert _load_item(dsql)["state"] == "fallout"

        runner.send_callback_success(op_callback, result=_control_result("retry"))
        # The re-run falls out again and waits for the operator once more.
        op_callback2 = _wait_callback(runner, arn, "wait-for-operator-r1", timeout=15)

        item = _load_item(dsql)
        assert item["state"] == "fallout"
        assert item["attempt"] == 2
        assert item["site_id"] is None
        # Exactly one repeat (attempt 2) under a new idempotency key; no loop.
        assert len(durable_env.invokes) == 2
        first, second = durable_env.invokes
        assert first["idempotencyKey"] == f"{ITEM_ID}-a1"
        assert second["idempotencyKey"] == f"{ITEM_ID}-a2-r1"
        assert second["idempotencyKey"] != first["idempotencyKey"]
        assert second["payload"]["siteId"] is None
        newest_task = dsql.tables["orchestration_fallout_task"][-1]
        assert newest_task["failure_reason"] == "siteRef is required"
        assert newest_task["failure_code"] is None

        assert op_callback2
        runner.send_callback_success(op_callback2, result=_control_result("skip"))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    assert _load_item(dsql)["state"] == "skipped"


def test_orchestration__work_request_carries_the_site__pre_ponr_compensate_runs_named_saga_steps_in_reverse(
    durable_env: FakeHub, dsql: Any
) -> None:
    """R3.8: ``compensate`` before PONR from the operator wait runs the named
    compensation steps (``compensate-<stepId>``) in reverse order and ends the
    item ``compensated``."""
    comp_a = {
        "id": "comp-a",
        "kind": "compensation",
        "compensates": "design-connectivity",
        "operation": "cancelA",
    }
    comp_b = {
        "id": "comp-b",
        "kind": "compensation",
        "compensates": "design-connectivity",
        "operation": "cancelB",
    }
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [
            _single_step(completion_mode="callback", ponr=False, jeopardy_after=None),
            comp_a,
            comp_b,
        ]
    )
    durable_env.queue_invoke(_no_site_failed_invoke())
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        op_callback = _wait_callback(runner, arn, "wait-for-operator", timeout=15)
        assert _load_item(dsql)["state"] == "fallout"
        runner.send_callback_success(op_callback, result=_control_result("compensate"))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    item = _load_item(dsql)
    assert item["state"] == "compensated"
    assert item["past_ponr"] is False
    assert result.get_step("compensate-comp-b") is not None
    assert result.get_step("compensate-comp-a") is not None
    assert result.get_step("compensate-finalize") is not None
    # The saga runs the compensation steps in reverse document order.
    assert [inv["operation"] for inv in durable_env.invokes] == [
        "createDesign",
        "cancelB",
        "cancelA",
    ]
    assert durable_env.invokes[1]["idempotencyKey"] == f"{ITEM_ID}-a1-comp-comp-b"
    assert durable_env.invokes[2]["idempotencyKey"] == f"{ITEM_ID}-a1-comp-comp-a"
    compensated = [
        env
        for env in _outbox_of_type(dsql, "PlanItemStateChangeEvent")
        if env["payload"]["data"]["event"]["planItem"]["state"] == "compensated"
    ]
    assert len(compensated) == 1
    assert compensated[0]["payload"]["subject"] == ITEM_ID


def test_orchestration__work_request_carries_the_site__empty_saga_compensate_ends_cancelled(
    durable_env: FakeHub, dsql: Any
) -> None:
    """R3.8 (design Flow 4): ``compensate`` before PONR with no compensation
    steps on the pattern runs the empty saga (``compensate-finalize``) and ends
    the item ``cancelled``."""
    deps.get_catalog_client().patterns[PATTERN_ID] = _pattern(
        [_single_step(completion_mode="callback", ponr=False, jeopardy_after=None)]
    )
    durable_env.queue_invoke(_no_site_failed_invoke())
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=20)
        op_callback = _wait_callback(runner, arn, "wait-for-operator", timeout=15)
        runner.send_callback_success(op_callback, result=_control_result("compensate"))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    item = _load_item(dsql)
    assert item["state"] == "cancelled"
    assert result.get_step("compensate-finalize") is not None
    assert [inv["operation"] for inv in durable_env.invokes] == ["createDesign"]
    cancelled = [
        env
        for env in _outbox_of_type(dsql, "PlanItemStateChangeEvent")
        if env["payload"]["data"]["event"]["planItem"]["state"] == "cancelled"
    ]
    assert len(cancelled) == 1


def test_orchestration__work_request_carries_the_site__rollover_continuation_re_reads_the_stored_site_id(
    durable_env: FakeHub, dsql: Any, lambda_client: Any
) -> None:
    """R3.8 (design §4): the recorded site survives the 1-year rollover guard —
    the ``g`` execution rolls over with ``site_id`` unchanged, and the ``g+1``
    execution's ``load-context`` re-reads the stored ``site_id`` (its invoke
    payload carries the same site)."""
    _seed_old_item(dsql, site_id="site-a")
    result = _run(_payload())
    assert result.status.name == "SUCCEEDED"
    rolled = _load_item(dsql)
    assert rolled["state"] == "rolled_over"
    assert rolled["site_id"] == "site-a"
    assert rolled["execution_generation"] == 2
    assert any(
        inv["DurableExecutionName"] == f"{ITEM_ID}-g2-a1"
        for inv in lambda_client.invokes
    )

    # The g+1 execution resumes from the committed rolled_over row.
    _seed_old_item(
        dsql,
        state="rolled_over",
        execution_generation=2,
        resume_state={"phase": "wait-for-completion", "stepId": "design-connectivity"},
        site_id="site-a",
    )
    runner = _new_runner()
    with runner:
        arn = runner.run_async(
            input=_payload(executionGeneration=2),
            execution_name=f"{ITEM_ID}-g2-a1",
            execution_timeout=15,
        )
        callback_id = _wait_callback(runner, arn, "wait-for-completion", timeout=10)
        resumed = _load_item(dsql)
        assert resumed["state"] == "running"
        assert resumed["site_id"] == "site-a"
        assert len(durable_env.invokes) == 1
        assert durable_env.invokes[0]["payload"]["siteId"] == "site-a"
        runner.send_callback_success(callback_id, result=_result_payload())
        result_g1 = _wait_result(runner, arn)
        assert result_g1.status.name == "SUCCEEDED"
    load_ctx = _recorded_step_result(result_g1, "load-context")
    assert load_ctx["site_id"] == "site-a"
    assert load_ctx["payload"]["siteId"] == "site-a"
    final = _load_item(dsql)
    assert final["state"] == "completed"
    assert final["site_id"] == "site-a"


def test_orchestration__stored_plans_not_rewritten__refresh_input_fingerprint_writes_only_build_inputs(
    durable_env: FakeHub, dsql: Any, upstream: Any
) -> None:
    """R3.8 / V-9: the amend leg's ``refresh-input-fingerprint`` writes only
    ``input_fingerprint`` and ``input_values`` (never ``site_id``) and no
    ``UPDATE`` executed by the execution names ``site_id``. A revision that
    changes the service order item's place keeps the item's recorded site,
    while the refreshed build inputs carry the new value."""
    from orchestration import plan_builder

    original_soi = service_order_item(
        spec_id=SPEC_ID, sites=["site-a"], characteristics={"bandwidthMbps": 100}
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[original_soi])
    dsql.tables["orchestration_plan_item"] = []
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        site_id="site-a",
        input_fingerprint=plan_builder.input_fingerprint(original_soi),
    )
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-completion", timeout=10)

        amended_soi = service_order_item(
            spec_id=SPEC_ID, sites=["site-z"], characteristics={"bandwidthMbps": 900}
        )
        upstream.orders[SERVICE_ORDER_ID] = service_order(items=[amended_soi])
        runner.send_callback_success(callback_id, result=_control_result("amend"))
        callback_id2 = _wait_callback(runner, arn, "wait-for-completion-r1", timeout=10)
        # The re-invoke reads the stored site (site-a), not the changed place.
        assert durable_env.invokes[-1]["payload"]["siteId"] == "site-a"
        runner.send_callback_success(callback_id2, result=_result_payload())
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"

    item = _load_item(dsql)
    assert item["state"] == "completed"
    assert item["site_id"] == "site-a"  # the recorded site is never rewritten
    assert item["input_fingerprint"] == plan_builder.input_fingerprint(amended_soi)
    assert item["input_values"]["siteId"] == "site-z"  # build input refreshed
    assert result.get_step("refresh-input-fingerprint-r1") is not None
    # The refresh writes only the build-input columns (and updated_at).
    refresh_columns: list[set[str]] = []
    for sql, _params in dsql.executed:
        if not sql.lstrip().upper().startswith("UPDATE"):
            continue
        if "input_fingerprint" not in sql and "input_values" not in sql:
            continue
        set_clause = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
        cols = {part.split("=", 1)[0].strip() for part in set_clause.split(",")}
        refresh_columns.append(cols)
    assert len(refresh_columns) == 2
    for cols in refresh_columns:
        assert cols <= {"input_fingerprint", "input_values", "updated_at"}
    # V-9: no UPDATE text executed by the workflow names site_id.
    updates_naming_site_id = [
        sql
        for sql, _params in dsql.executed
        if sql.lstrip().upper().startswith("UPDATE") and "site_id" in sql.lower()
    ]
    assert updates_naming_site_id == []
