"""The ``orchestration.plan-item`` durable function (ADR-0020) — one
execution per plan item.

``@durable_execution`` handler over the stable-tuple invoke payload
``{planItemId, executionGeneration, attempt}``. Named steps: ``load-context``,
``invoke-system`` (hub ``/invoke`` with ``<planItemId>-a<attempt>``;
``assert_no_secrets`` before persisting ``external_refs`` — TM-ORCH-06),
``wait-for-completion`` (the one active callback carries ``{kind:"result"}``
or ``{kind:"control"}``; every control payload re-validated against the
execution's own phase + PONR position — TM-ORCH-02), ``poll-for-completion``
(``wait_for_condition`` fallback), ``raise-jeopardy``, ``fallout``,
``wait-for-operator``, ``complete-item``, ``skip``, ``compensate`` (reversed
named steps) and the rollover guard (``365d − elapsed − margin``;
``resume_state`` + self-invoke at generation ``g+1``). Code outside steps is
deterministic; no secrets or PII in step results.

**The callback-id mechanics (pinned resolution, board challenge to
technical-designer):** the design's ``invoke-system`` says the ``callbackId``
is "a UUIDv4 generated inside the step". A raw UUIDv4 is **not** a valid
durable callback id — the hub's durable completion calls
``SendDurableExecutionCallbackSuccess`` with a callback id the durable service
issued via ``create_callback``. The execution therefore creates the callback
with ``context.create_callback`` (a durable, checkpointed operation — stable
across replays, satisfying the replay rule's intent) and passes that id to the
hub's ``/invoke``. The step structure and semantics are unchanged.
"""

from __future__ import annotations

import json
import logging
import math
import os
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Literal

from aws_durable_execution_sdk_python import (
    DurableContext,
    WaitForConditionError,
    durable_execution,
)
from aws_durable_execution_sdk_python.config import CallbackConfig, Duration, StepConfig
from aws_durable_execution_sdk_python.exceptions import (
    CallbackExternalError,
    CallbackTimeoutError,
    StepError,
)
from aws_durable_execution_sdk_python.retries import (
    RetryDecision,
    RetryStrategyConfig,
    create_retry_strategy,
)
from aws_durable_execution_sdk_python.types import (
    StepContext,
    WaitForConditionCheckContext,
)
from aws_durable_execution_sdk_python.waits import (
    WaitForConditionConfig,
    WaitStrategyConfig,
    create_wait_strategy,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from galaxy_common import db
from galaxy_common.events import EventSpec, OutboxRow
from galaxy_common.secrets import assert_no_secrets
from orchestration import audit, deps, domain, events, plan_builder, repository
from orchestration.item_completion import record_completion

__all__ = ["handler"]

logger = logging.getLogger(__name__)

#: The durable-execution limit (the 1-year guardrail) and the rollover margin.
DURABLE_LIMIT_DAYS = 365
DEFAULT_MARGIN_DAYS = 7

#: The two wait phases a control callback can land in (the domain's constants).
WAIT_FOR_COMPLETION = domain.WAIT_FOR_COMPLETION
WAIT_FOR_OPERATOR = domain.WAIT_FOR_OPERATOR

#: Manual-path guarded item transitions (design §3.4/§7.2 — add-capability-
#: registry). Every manual-path write is a conditional UPDATE on the expected
#: state; rowcount 0 is the caller's no-op (never a blind overwrite). The
#: literals are fixed and parameterized (AGENTS.md §8.4); the repository owns
#: the shared manual-task SQL, and these transitions live here because only
#: the durable execution issues them.
_GUARDED_ITEM_STATE = (
    "UPDATE orchestration_plan_item "
    "SET state = %s, state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)
_GUARDED_ITEM_FALLOUT = (
    "UPDATE orchestration_plan_item "
    "SET state = %s, last_error = %s, state_changed_at = now(), updated_at = now() "
    "WHERE id = %s AND state = %s"
)


class RetryableInvokeError(Exception):
    """A **retryable** invoke failure (the hub's ``error.retryable`` is true and
    the code is not in the pattern's ``nonRetryableErrors``). Raising it inside
    the ``invoke-system`` step lets the SDK's durable step-retry layer retry the
    step per the pattern's ``retryPolicy`` (ADR-0020 decision 5 — the first
    retry layer). A non-retryable failure never raises this — it returns the
    failed result and goes straight to fallout — so the strategy retries **only**
    this exception type (layered, never doubled)."""

    def __init__(self, code: str | None, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


#: The outbox rows written by the transaction attempt in progress
#: (:func:`_commit_and_publish`).
_written_rows: ContextVar[list[OutboxRow] | None] = ContextVar(
    "orchestration_item_written_rows", default=None
)


def _write_outbox(conn: Any, spec: EventSpec, *, correlation_id: str) -> None:
    """Insert the outbox row in the caller's transaction and note it for the
    publish that follows the commit."""
    row = events.write_outbox(conn, spec, correlation_id=correlation_id)
    rows = _written_rows.get()
    if rows is not None:
        rows.append(row)


def _commit_and_publish[T](work: Callable[[Any], T]) -> T:
    """Run ``work`` in one OCC-guarded transaction, then publish the outbox
    rows it committed (AGENTS.md §2.4: publish right after commit). Without
    this the coordinator learns of a finished item only from the event-hub
    sweeper, one to two minutes later for every step of a plan.

    Runs inside a durable step, so a replay does not publish again. Publishing
    never raises: a row that fails to publish stays unpublished and the sweeper
    recovers it. Consumers dedupe on the event id."""
    rows: list[OutboxRow] = []

    def attempt(conn: Any) -> T:
        rows.clear()  # an OCC retry re-runs work; its first rows rolled back
        return work(conn)

    token = _written_rows.set(rows)
    try:
        result = db.transaction(attempt, provider=deps.get_provider())
    finally:
        _written_rows.reset(token)
    events.publish_rows(rows, provider=deps.get_provider())
    return result


def _make_retry_strategy(
    retry_policy: dict[str, Any],
) -> Callable[[Exception, int], RetryDecision]:
    """Map the pattern's ``retryPolicy`` (``maxAttempts``, ``initialInterval``,
    ``backoffCoefficient``, ``maxInterval``) onto the SDK's durable step-retry
    strategy (ADR-0020 decision 5). Only :class:`RetryableInvokeError` is
    retried (the invoke step raises it only for a retryable failure whose code
    is not in ``nonRetryableErrors``); with no ``retryPolicy`` the max attempts
    is 1, so a failure falls out without a retry."""
    max_attempts = int(retry_policy.get("maxAttempts", 1))
    initial = _parse_duration_seconds(retry_policy.get("initialInterval")) or 30.0
    max_delay = _parse_duration_seconds(retry_policy.get("maxInterval")) or 900.0
    backoff = float(retry_policy.get("backoffCoefficient", 2.0))
    return create_retry_strategy(
        RetryStrategyConfig(
            max_attempts=max_attempts,
            initial_delay=Duration.from_seconds(initial),
            max_delay=Duration.from_seconds(max_delay),
            backoff_rate=backoff,
            retryable_error_types=[RetryableInvokeError],
        )
    )


# --------------------------------------------------------------------------
# Closed payload models (validated at entry — external input)
# --------------------------------------------------------------------------


class InvokePayload(BaseModel):
    """The stable-tuple invoke payload (design › Workflows — nothing else)."""

    model_config = ConfigDict(extra="forbid")

    planItemId: str = Field(min_length=1)
    executionGeneration: int = Field(ge=1)
    attempt: int = Field(ge=1)


class ResultCallback(BaseModel):
    """The hub's durable completion (``{kind:"result", …}``) or the data-free
    manual-task completion signal (``{kind:"result", source:"manualTask",
    manualTaskId}`` — design §8.3; no completion data)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["result"]
    source: Literal["manualTask"] | None = None
    manualTaskId: str | None = None
    externalRef: str | None = None
    confirmationId: str | None = None
    data: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class ControlCallback(BaseModel):
    """A control command (``{kind:"control", command}``) from the coordinator
    or a fallout action."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["control"]
    command: str = Field(min_length=1)


def _validate_payload(event: Any) -> InvokePayload:
    """Validate the stable-tuple invoke payload at entry (a malformed payload
    fails the execution — it can never become valid by replay)."""
    if isinstance(event, (bytes, bytearray)):
        event = json.loads(event)
    if not isinstance(event, dict):
        raise ValidationError.from_exception_data("InvokePayload", [])
    # A malformed payload raises ``ValidationError`` (fail the execution).
    return InvokePayload.model_validate(event)


def _parse_callback_payload(raw: Any) -> ResultCallback | ControlCallback:
    """Parse + validate a callback payload against the closed models. The
    hub delivers JSON bytes; a control callback is JSON bytes too."""
    if isinstance(raw, (bytes, bytearray)):
        raw = json.loads(raw)
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValidationError.from_exception_data("callback", [])
    if raw.get("kind") == "result":
        return ResultCallback.model_validate(raw)
    return ControlCallback.model_validate(raw)


# --------------------------------------------------------------------------
# Time helpers (all called INSIDE steps — time is non-deterministic)
# --------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _margin_days() -> int:
    raw = os.environ.get("GALAXY_ROLLOVER_MARGIN_DAYS", "")
    try:
        return int(raw) if raw else DEFAULT_MARGIN_DAYS
    except ValueError:
        return DEFAULT_MARGIN_DAYS


def _parse_iso(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _parse_duration_seconds(value: Any) -> float | None:
    """Parse an ISO-8601 duration (``P10D``, ``PT30S``, ``P1DT12H``) to
    seconds; None when absent/malformed."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if not text.startswith("P"):
        return None
    try:
        days = 0.0
        hours = 0.0
        minutes = 0.0
        seconds = 0.0
        date_part, _, time_part = text.partition("T")
        body = date_part[1:]
        year = _dur_number(body, "Y")
        month = _dur_number(body, "M")
        day = _dur_number(body, "D")
        if year is not None:
            days += year * 365.0
        if month is not None:
            days += month * 30.0
        if day is not None:
            days += day
        if time_part:
            hours = _dur_number(time_part, "H") or 0.0
            minutes = _dur_number(time_part, "M") or 0.0
            seconds = _dur_number(time_part, "S") or 0.0
        return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds
    except (ValueError, IndexError):
        return None


def _dur_number(text: str, unit: str) -> float | None:
    marker = text.find(unit)
    if marker < 0:
        # 'M' is ambiguous (month vs minute) — the caller passes the right part.
        return None
    start = marker
    while start > 0 and (text[start - 1].isdigit() or text[start - 1] == "."):
        start -= 1
    end = marker
    while end < len(text) and (text[end].isdigit() or text[end] == "."):
        end += 1
    if start == end:
        return None
    return float(text[start:end])


# --------------------------------------------------------------------------
# The handler
# --------------------------------------------------------------------------


@durable_execution
def handler(event: Any, context: DurableContext) -> dict[str, Any]:
    """The durable plan-item execution (one per plan item)."""
    payload = _validate_payload(event)
    item_id = payload.planItemId
    generation = payload.executionGeneration
    attempt = payload.attempt
    execution_name = f"{item_id}-g{generation}-a{attempt}"
    execution_arn = context.execution_context.durable_execution_arn

    # load-context (step) — read the item + plan, resolve the pattern, build
    # the context. All I/O + time + the execution stamp happen inside the step.
    ctx = context.step(
        _make_load_context(item_id, generation, attempt, execution_name, execution_arn),
        name="load-context",
    )

    # A missing or already-terminal item: no-op (the coordinator cancelled it,
    # or it never existed — the sweeper reconciles).
    if ctx.get("item_state") in domain.ITEM_TERMINAL_STATES:
        return {"status": "noop", "itemState": ctx.get("item_state")}

    if ctx.get("manual"):
        return _run_manual(
            context,
            ctx,
            attempt=attempt,
            reentry=0,
            resume=ctx.get("manual_resume"),
        )
    if ctx["completion_mode"] == "sync":
        return _run_sync(context, ctx)
    return _invoke_and_wait(context, ctx, attempt=attempt, reentry=0)


# --------------------------------------------------------------------------
# load-context
# --------------------------------------------------------------------------


def _make_load_context(
    item_id: str,
    generation: int,
    attempt: int,
    execution_name: str,
    execution_arn: str,
) -> Callable[[StepContext], dict[str, Any]]:
    """The ``load-context`` step factory: read the item + plan rows, resolve
    the published pattern version + step, build the mapped payload, compute the
    correlation id / completion mode / timeout / jeopardyAfter / retry policy /
    PONR position / compensation list, write ``execution_arn``/``execution_name``
    and (on a rollover resume) read ``resume_state``. Returns a closed context
    dict — **no secrets or PII** (the SDK checkpoints step results)."""

    def load_context(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> dict[str, Any] | None:
            item = repository.load_item(conn, item_id)
            if item is None:
                return None
            plan = repository.load_plan(conn, str(item["plan_id"]))
            if plan is None:
                return None
            was_rolled_over = item["state"] == "rolled_over"
            # A rollover resume: the g+1 execution's load-context transitions
            # ``rolled_over → running`` (a normal start event; the coordinator
            # no-ops on it via the state guard) and continues from
            # ``resume_state`` (ADR-0020 decision 4).
            if was_rolled_over:
                repository.update_item_state(conn, item_id, state="running")
                item = repository.load_item(conn, item_id)
                assert item is not None
                # add-entity-audit-trail: the rollover-resume transition
                # (rolled_over → running), in this same transaction.
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=item_id,
                    action="stateChange",
                    actor=audit.system_actor(),
                    correlation_id=f"orch-{item_id}-g{generation}-a{attempt}",
                    order_id=str(plan["product_order_id"]),
                    old_values={"state": "rolled_over"},
                    new_values={"state": "running"},
                )
            repository.update_item_execution(
                conn,
                item_id,
                execution_arn=execution_arn,
                execution_name=execution_name,
            )
            return {"item": item, "plan": plan, "was_rolled_over": was_rolled_over}

        loaded = _commit_and_publish(work)
        if loaded is None:
            # The item (or its plan) is gone — a no-op context.
            return {"item_state": "missing"}
        item = loaded["item"]
        was_rolled_over = bool(loaded.get("was_rolled_over"))

        # Resolve the pattern at the stamped version (an in-flight plan keeps
        # its version — D1) and fetch this item's step.
        pattern = deps.get_catalog_client().get_pattern(str(item["pattern_id"]))
        steps = pattern.get("steps") or []
        step = next(
            (
                s
                for s in steps
                if isinstance(s, dict) and s.get("id") == item["step_id"]
            ),
            None,
        )
        if step is None:
            raise RuntimeError(
                f"pattern '{item['pattern_id']}' has no step '{item['step_id']}'"
            )

        # The mapped payload: the service order item's characteristics (the hub
        # maps them — JSONata). Read the current service order (trigger, not
        # data source).
        order = deps.get_upstream_client().get_service_order(
            str(item["service_order_id"])
        )
        soi = next(
            (
                s
                for s in order.get("serviceOrderItem") or []
                if isinstance(s, dict)
                and str(s.get("id")) == item["service_order_item_id"]
            ),
            None,
        )
        service = (soi or {}).get("service") or {}
        mapped_payload = {
            "serviceOrderItemId": item["service_order_item_id"],
            "siteId": item.get("site_id"),
            "serviceCharacteristic": service.get("serviceCharacteristic") or [],
        }
        # The current build-input fingerprint (the same SHA-256 the plan builder
        # stamps at build time). The amend leg refreshes the item's
        # ``input_fingerprint`` column with it (D8) so the next revision's diff
        # compares against the amended build inputs. ``current_input_values``
        # is the field-wise payload (add-entity-audit-trail, m-1555 item 3) —
        # the amend leg refreshes ``input_values`` with the same lifecycle.
        current_fingerprint = (
            plan_builder.input_fingerprint(soi) if soi is not None else None
        )
        current_input_values = (
            plan_builder.input_values(soi) if soi is not None else None
        )

        # The PONR position (the control-callback rule table classifies
        # against it) over the plan's items.
        def ponr_work(conn: Any) -> list[dict[str, Any]]:
            return repository.load_items_for_plan(conn, str(item["plan_id"]))

        all_items = _commit_and_publish(ponr_work)
        item_views = [domain.ItemView.from_row(row) for row in all_items]
        self_view = domain.ItemView.from_row(item)
        ponr_position = domain.compute_ponr_position(item=self_view, items=item_views)

        # The compensation list: the pattern's compensation step(s) that
        # compensate this item's step (reverse order of the completed forward
        # steps — here, this step's compensation).
        compensations = _compensations_for(steps, str(item["step_id"]), step)

        # The target resolves from the pinned columns (design §7.1,
        # add-capability-registry): an automated capability item takes the
        # pinned system/operation/completion-mode (the pattern step fields are
        # ignored); a manual item makes no external call; a NULL adapter_kind
        # (fixed-system or pre-existing row) keeps the delivered pattern-step
        # fallback. No resolution call ever happens here.
        adapter_kind = item.get("adapter_kind")
        capability_name = item.get("capability_name")
        manual = False
        if adapter_kind == "automated":
            raw_system = item.get("resolved_system_id")
            raw_operation = item.get("resolved_operation")
            raw_mode = item.get("resolved_completion_mode")
            if not raw_system or not raw_operation or not raw_mode:
                raise RuntimeError(
                    f"automated capability item '{item_id}' is missing its "
                    "pinned routing columns"
                )
            system = str(raw_system)
            operation = str(raw_operation)
            completion_mode: str | None = str(raw_mode)
        elif adapter_kind == "manual":
            system = ""
            operation = ""
            completion_mode = None
            manual = True
        elif adapter_kind is None:
            system = str(step.get("system", ""))
            operation = str(step.get("operation", ""))
            completion_mode = str(step.get("completionMode", "callback"))
        else:
            raise RuntimeError(
                f"item '{item_id}' has unknown adapter_kind {adapter_kind!r}"
            )

        timeout_seconds = _parse_duration_seconds(step.get("timeout")) or 86400.0
        jeopardy_after = _parse_duration_seconds(step.get("jeopardyAfter"))
        wait_seconds = jeopardy_after if jeopardy_after is not None else timeout_seconds
        poll_interval = _parse_duration_seconds(step.get("pollInterval")) or 60.0

        # The correlation id: deterministic from the item (stable across
        # replays; the invoke payload carries no per-trigger value).
        correlation_id = f"orch-{item_id}-g{generation}-a{attempt}"

        # The rollover resume: on a rolled_over item, read resume_state.
        resume_state = item.get("resume_state")
        phase = WAIT_FOR_COMPLETION
        if item.get("state") == "rolled_over" and isinstance(resume_state, dict):
            phase = str(resume_state.get("phase", WAIT_FOR_COMPLETION))
        manual_resume = (
            resume_state if was_rolled_over and isinstance(resume_state, dict) else None
        )

        return {
            "item_id": item_id,
            "plan_id": str(item["plan_id"]),
            "item_state": str(item["state"]),
            "service_order_id": str(item["service_order_id"]),
            "product_order_id": str(item["product_order_id"]),
            "service_order_item_id": str(item["service_order_item_id"]),
            "pattern_id": str(item["pattern_id"]),
            "pattern_version": int(item["pattern_version"]),
            "step_id": str(item["step_id"]),
            "step_name": item.get("step_name"),
            "site_id": item.get("site_id"),
            "system": system,
            "operation": operation,
            "completion_mode": completion_mode,
            "capability": capability_name,
            "adapter_kind": adapter_kind,
            "manual": manual,
            "manual_task_id": item.get("manual_task_id"),
            "manual_resume": manual_resume,
            "poll_interval": poll_interval,
            "timeout_seconds": timeout_seconds,
            "jeopardy_after_seconds": jeopardy_after,
            "wait_seconds": wait_seconds,
            "retry_policy": step.get("retryPolicy") or {},
            "ponr": bool(item.get("ponr", False)),
            "past_ponr": bool(item.get("past_ponr", False)),
            "ponr_position": ponr_position,
            "correlation_id": correlation_id,
            "execution_name": execution_name,
            "execution_arn": execution_arn,
            # The execution generation's start: the item's ``state_changed_at``
            # (the moment the coordinator started it / the rollover
            # continuation re-started it), falling back to now. The rollover
            # guard measures ``elapsed = now − execution_started_at`` against
            # the 1-year cap.
            "execution_started_at": (
                _parse_iso(item.get("state_changed_at")) or _now()
            ).isoformat(),
            "payload": mapped_payload,
            "current_fingerprint": current_fingerprint,
            "current_input_values": current_input_values,
            "compensations": compensations,
            "phase": phase,
            "attempt": attempt,
            "execution_generation": generation,
        }

    return load_context


def _compensations_for(
    steps: list[Any], step_id: str, step: dict[str, Any]
) -> list[dict[str, Any]]:
    """The compensation operations for a forward step: a ``kind: compensation``
    step that ``compensates`` it, else the step's inline ``compensate`` field.
    Returned in reverse order of the completed forward steps (here: this step)."""
    out: list[dict[str, Any]] = []
    for candidate in steps:
        if (
            isinstance(candidate, dict)
            and candidate.get("kind") == "compensation"
            and candidate.get("compensates") == step_id
        ):
            out.append(
                {
                    "step_id": str(candidate.get("id", f"comp-{step_id}")),
                    "operation": str(
                        (candidate.get("compensate") or {}).get("operation")
                        or candidate.get("operation", "")
                    ),
                    "system": str(candidate.get("system", "")),
                }
            )
    if not out:
        inline = step.get("compensate")
        if isinstance(inline, dict) and inline.get("operation"):
            out.append(
                {
                    "step_id": f"comp-{step_id}",
                    "operation": str(inline["operation"]),
                    "system": str(step.get("system", "")),
                }
            )
    return out


# --------------------------------------------------------------------------
# The sync path
# --------------------------------------------------------------------------


def _run_sync(context: DurableContext, ctx: dict[str, Any]) -> dict[str, Any]:
    """``completion_mode: sync`` — invoke, then complete (or fallout). Sync
    items complete without a wait, so the amend/retry control-callback legs do
    not apply to them (there is no active callback to receive a command)."""
    invoke_result = context.step(
        _make_invoke_system(ctx, None, int(ctx["attempt"]), 0), name="invoke-system"
    )
    if invoke_result["status"] == "completed":
        context.step(_make_complete_item(ctx), name="complete-item")
        return {"status": "completed"}
    return _handle_failure(context, ctx, invoke_result, 0)


# --------------------------------------------------------------------------
# The callback / poll path
# --------------------------------------------------------------------------


def _suffix(reentry: int) -> str:
    """The operation-name suffix for a re-entry (amend / retry). Re-entry 0 is
    the initial run (no suffix); each amend/retry re-entry gets ``-r<k>``. The
    counter is derived from the checkpointed callback payload, so the name at
    every operation position is deterministic across replays (the SDK validates
    the name per position)."""
    return "" if reentry == 0 else f"-r{reentry}"


def _invoke_and_wait(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    attempt: int,
    reentry: int,
) -> dict[str, Any]:
    """The invoke + wait-for-completion flow — shared by the initial run
    (``reentry=0``) and the amend/retry re-entries (``reentry=k``). The
    rollover guard, the callback and the invoke carry the re-entry suffix so
    every re-run is a distinct, deterministically-named operation.

    **Reconciliation (pinned):** the execution **self-heals** the amend/retry
    re-run legs — the re-invoked step runs inside THIS execution (a fresh named
    invoke + wait), so no sweeper/coordinator reconciliation is needed for the
    control-callback path. The coordinator's re-invoke (``commands``) only
    covers the *execution-already-ended* retry path; the sweeper only covers
    *unconfirmed starts* (``execution_arn`` null)."""
    suffix = _suffix(reentry)
    wait_seconds = float(ctx["wait_seconds"])
    guard = context.step(
        _make_rollover_guard(ctx, wait_seconds), name=f"rollover-guard{suffix}"
    )
    if guard.get("rollover"):
        return _run_rollover(context, ctx)
    capped = float(guard.get("capped_wait", wait_seconds))

    callback = context.create_callback(
        name=f"wait-for-completion{suffix}",
        config=CallbackConfig(timeout=Duration.from_seconds(capped)),
    )
    # The durable step-retry layer (ADR-0020 decision 5): the invoke step's
    # retry_strategy retries a RetryableInvokeError per the pattern's
    # retryPolicy; exhausted retries surface as StepError → fallout.
    retry_strategy = _make_retry_strategy(ctx.get("retry_policy") or {})
    try:
        invoke_result = context.step(
            _make_invoke_system(ctx, callback.callback_id, attempt, reentry),
            name=f"invoke-system{suffix}",
            config=StepConfig(retry_strategy=retry_strategy),
        )
    except StepError as exc:
        return _handle_failure(
            context,
            ctx,
            {
                "status": "failed",
                "external_ref": None,
                "data": None,
                "error": {"retryable": False, "message": str(exc)},
            },
            reentry,
        )
    if invoke_result["status"] == "failed":
        return _handle_failure(context, ctx, invoke_result, reentry)

    return _wait_for_completion(
        context,
        ctx,
        callback,
        attempt=attempt,
        reentry=reentry,
        external_ref=invoke_result.get("external_ref"),
    )


def _wait_for_completion(
    context: DurableContext,
    ctx: dict[str, Any],
    callback: Any,
    *,
    attempt: int,
    reentry: int,
    external_ref: str | None,
) -> dict[str, Any]:
    """Wait for the one active callback (result or control). First completion
    wins; an invalid control command is a no-op + audit and re-enters the wait
    with a fresh callback id — **the rollover guard applies to the re-entry
    wait** (design › Control-callback validation), rolling over instead of
    re-entering when the cap would be hit."""
    suffix = _suffix(reentry)
    iteration = 0
    while True:
        iteration += 1
        if iteration > 1:
            # Re-enter with a fresh callback id (the invalid command consumed
            # the previous one). The rollover guard applies (RC-7): the re-entry
            # wait is capped like the initial one, and a near-cap execution rolls
            # over instead of re-entering. The name is
            # ``wait-for-completion-<iteration>`` (the iteration counter makes
            # it unique; across re-entries the position-based operation id keeps
            # replay deterministic).
            guard = context.step(
                _make_rollover_guard(ctx, float(ctx["wait_seconds"])),
                name=f"rollover-guard-reentry-{iteration}",
            )
            if guard.get("rollover"):
                return _run_rollover(context, ctx)
            capped = float(guard.get("capped_wait", ctx["wait_seconds"]))
            callback = context.create_callback(
                name=f"wait-for-completion-{iteration}",
                config=CallbackConfig(timeout=Duration.from_seconds(capped)),
            )
            context.step(
                _make_update_callback(ctx, callback.callback_id),
                name=f"refresh-callback-{iteration}",
            )

        try:
            raw = callback.result()
        except CallbackTimeoutError:
            # Wait timeout → raise jeopardy, then switch to polling.
            context.step(_make_raise_jeopardy(ctx), name=f"raise-jeopardy{suffix}")
            return _run_polling(context, ctx, reentry, external_ref)
        except CallbackExternalError:
            return _handle_fallout(context, ctx, "callback failed externally", reentry)

        # Validate against the closed models; assert_no_secrets before logging
        # (TM-ORCH-06).
        payload = _parse_callback_payload(raw)
        assert_no_secrets(payload.model_dump(), context="callback payload")
        logger.info(
            "callback received",
            extra={"kind": payload.kind, "itemId": ctx["item_id"]},
        )

        if payload.kind == "control":
            decision = domain.validate_control(
                payload.command,
                WAIT_FOR_COMPLETION,
                ctx["ponr_position"],
                False,
            )
            if not decision.accepted:
                # No-op + audit, never a state change; re-enter the wait.
                logger.warning(
                    "invalid control command (no-op + audit)",
                    extra={
                        "command": payload.command,
                        "reason": decision.reason,
                        "itemId": ctx["item_id"],
                    },
                )
                continue
            return _act_on_control(
                context, ctx, payload.command, attempt=attempt, reentry=reentry
            )

        # kind == "result"
        if payload.error is None:
            context.step(_make_complete_item(ctx), name=f"complete-item{suffix}")
            return {"status": "completed"}
        return _handle_failure(context, ctx, _result_to_invoke_result(payload), reentry)


def _act_on_control(
    context: DurableContext,
    ctx: dict[str, Any],
    command: str,
    *,
    attempt: int,
    reentry: int,
) -> dict[str, Any]:
    """Act on an accepted control command (the rule table already validated
    it against the execution's phase + PONR position)."""
    if command in ("cancel", "compensate"):
        return _run_compensation(context, ctx)
    if command == "skip":
        context.step(_make_skip(ctx), name=f"skip{_suffix(reentry)}")
        return {"status": "skipped"}
    if command == "retry":
        return _run_retry(context, ctx, reentry)
    if command == "amend":
        return _run_amend(context, ctx, attempt=attempt, reentry=reentry)
    return {"status": "noop"}


def _run_amend(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    attempt: int,
    reentry: int,
) -> dict[str, Any]:
    """The ``amend`` leg (design Flow 4 / spec "Pre-PONR change amends in
    place"): **re-run ``load-context``** against the amended plan — the fresh
    context carries the post-revision pattern/step set and mapped payload —
    refresh the item's ``input_fingerprint`` to the amended build inputs (D8),
    then **continue** by re-invoking the system and re-waiting (``reentry+1``).

    The execution **self-heals** this leg (pinned in :func:`_invoke_and_wait`):
    the re-invoked step runs inside this execution, so there is no reconciling
    gap."""
    next_reentry = reentry + 1
    suffix = _suffix(next_reentry)
    # Re-run load-context against the amended plan (a fresh named step — the
    # coordinator's apply_amendment has committed the revision).
    fresh = context.step(
        _make_load_context(
            str(ctx["item_id"]),
            int(ctx["execution_generation"]),
            attempt,
            str(ctx["execution_name"]),
            str(ctx["execution_arn"]),
        ),
        name=f"load-context-amend{suffix}",
    )
    if fresh.get("item_state") in domain.ITEM_TERMINAL_STATES:
        # The item reached a terminal state while the amendment was in flight.
        return {"status": "noop", "itemState": fresh.get("item_state")}
    # Refresh the build-time fingerprint AND the field-wise input_values to
    # the amended build inputs (the same lifecycle — add-entity-audit-trail,
    # m-1555 item 3): the next revision's revisionAmended diff compares
    # against the amended inputs. A column write inside this existing step
    # (no new durable step).
    fingerprint = fresh.get("current_fingerprint")
    input_values = fresh.get("current_input_values")
    if isinstance(fingerprint, str) and fingerprint:
        context.step(
            _make_update_input_fingerprint(fresh, fingerprint, input_values),
            name=f"refresh-input-fingerprint{suffix}",
        )
    # Continue from the correct phase: re-invoke + re-wait with the fresh
    # context (the post-revision payload).
    return _invoke_and_wait(context, fresh, attempt=attempt, reentry=next_reentry)


def _make_update_input_fingerprint(
    ctx: dict[str, Any],
    fingerprint: str,
    input_values: dict[str, Any] | None,
) -> Callable[[StepContext], dict[str, Any]]:
    def update(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> None:
            repository.update_item_input_fingerprint(
                conn, str(ctx["item_id"]), input_fingerprint=fingerprint
            )
            if input_values is not None:
                repository.update_item_input_values(
                    conn, str(ctx["item_id"]), input_values=input_values
                )

        _commit_and_publish(work)
        return {"input_fingerprint": fingerprint}

    return update


def _run_retry(
    context: DurableContext, ctx: dict[str, Any], reentry: int
) -> dict[str, Any]:
    """The ``retry`` leg (design D7 / spec "Operator retries a fallout item"):
    **re-run from the failed step** with a new attempt. The item goes back to
    ``running`` (``retry-item``), then the failed step is re-invoked with the
    new attempt (a fresh idempotency key ``<planItemId>-a<new_attempt>`` so the
    hub does not replay the failed call) and the execution re-waits
    (``reentry+1``).

    The execution **self-heals** this leg (pinned in :func:`_invoke_and_wait`):
    the re-invoked step runs inside this execution, closing the
    execution-waiting retry path without a coordinator re-invoke."""
    new_attempt = int(ctx["attempt"]) + 1
    next_reentry = reentry + 1
    context.step(
        _make_retry_item(ctx, new_attempt), name=f"retry-item{_suffix(next_reentry)}"
    )
    if ctx.get("manual"):
        return _run_manual(
            context, ctx, attempt=new_attempt, reentry=next_reentry, resume=None
        )
    return _invoke_and_wait(context, ctx, attempt=new_attempt, reentry=next_reentry)


# --------------------------------------------------------------------------
# The manual-task path (add-capability-registry — design §7.2)
# --------------------------------------------------------------------------

#: The timeout fallout reason (the spec's "timeout as its failure reason").
MANUAL_TIMEOUT_REASON = "manual task timeout (step timeout)"


def _run_manual(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    attempt: int,
    reentry: int,
    resume: dict[str, Any] | None,
) -> dict[str, Any]:
    """``adapter_kind: manual`` — create (or reuse) the open manual task, wait
    on the durable callback primitive (no polling), and choreograph jeopardy,
    timeout fallout, cancellation, skip, amend and the rollover guard.

    Every step carries the delivered re-entry suffix ``-r<reentry>``; the
    reuse branch of ``create-manual-task`` is evaluated before the
    running-only skip (F-1 replay fix)."""
    suffix = _suffix(reentry)
    created = context.step(
        _make_create_manual_task(ctx), name=f"create-manual-task{suffix}"
    )
    if created.get("skipped"):
        return {"status": "noop", "itemState": created.get("item_state")}
    task_id = str(created["task_id"])
    wait_started_at = str(created["wait_started_at"])
    jeopardy_raised = bool(created.get("jeopardy_raised"))
    if isinstance(resume, dict) and resume.get("jeopardyRaised"):
        jeopardy_raised = True
    return _wait_manual(
        context,
        ctx,
        attempt=attempt,
        reentry=reentry,
        task_id=task_id,
        wait_started_at=wait_started_at,
        jeopardy_raised=jeopardy_raised,
    )


def _make_create_manual_task(
    ctx: dict[str, Any],
) -> Callable[[StepContext], dict[str, Any]]:
    """The ``create-manual-task`` step (one OCC-guarded transaction): the
    reuse branch (open task referenced by ``manual_task_id`` for state
    ``running`` or ``waiting`` — F-1 fix, evaluated BEFORE the running-only
    skip) returns the existing task and its ``created_at``; otherwise the
    guarded ``running → waiting`` transition, the open-task insert, two audits
    and exactly one waiting outbox row (published right after commit, AGENTS.md
    §2.4; the event-hub sweeper recovers a failed publish)."""

    def create_manual_task(step_ctx: StepContext) -> dict[str, Any]:
        item_id = str(ctx["item_id"])
        correlation_id = str(ctx["correlation_id"])
        order_id = str(ctx["product_order_id"])
        fallback_capability = str(ctx.get("capability") or "")

        def work(conn: Any) -> dict[str, Any]:
            item = repository.load_item(conn, item_id)
            if item is None:
                return {"skipped": True, "item_state": "missing"}
            state = str(item["state"])
            existing_task_id = item.get("manual_task_id")
            existing_task: dict[str, Any] | None = None
            if existing_task_id is not None:
                existing_task = repository.load_manual_task(conn, str(existing_task_id))
            # F-1 replay fix: a replay after a commit-before-checkpoint crash
            # sees the item already waiting with the open task. Evaluate reuse
            # whenever the pointer's task is open for running or waiting,
            # BEFORE the running-only skip.
            if (
                existing_task is not None
                and existing_task.get("state") == "open"
                and state in ("running", "waiting")
            ):
                task_id = str(existing_task["id"])
                if state == "running":
                    # Rollover-resumed (load-context moved rolled_over ->
                    # running): restore the waiting state without a new task,
                    # audit or event.
                    repository.transition_item_to_waiting_manual(conn, item_id, task_id)
                item = repository.load_item(conn, item_id)
                assert item is not None
                return {
                    "task_id": task_id,
                    "wait_started_at": str(existing_task["created_at"]),
                    "jeopardy_raised": bool(item.get("jeopardy")),
                    "created": False,
                    "skipped": False,
                }
            if state in domain.ITEM_TERMINAL_STATES or state != "running":
                return {"skipped": True, "item_state": state}
            new_task_id = str(uuid.uuid4())
            if not repository.transition_item_to_waiting_manual(
                conn, item_id, new_task_id
            ):
                return {"skipped": True, "item_state": state}
            characteristics = list(ctx["payload"].get("serviceCharacteristic") or [])
            assert_no_secrets(
                {"characteristics": characteristics},
                context="manual task characteristics",
            )
            capability = str(item.get("capability_name") or fallback_capability)
            repository.insert_manual_task(
                conn,
                task_id=new_task_id,
                plan_item_id=item_id,
                plan_id=str(ctx["plan_id"]),
                product_order_id=order_id,
                service_order_id=str(ctx["service_order_id"]),
                service_order_item_id=str(ctx["service_order_item_id"]),
                site_id=ctx.get("site_id"),
                capability=capability,
                characteristics=characteristics,
            )
            task = repository.load_manual_task(conn, new_task_id)
            assert task is not None
            audit.write(
                conn,
                entity_type="manualTask",
                entity_id=new_task_id,
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={},
                new_values={"state": "open"},
                context={"capability": capability, "planItemId": item_id},
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"state": "running"},
                new_values={"state": "waiting"},
                context={
                    "capability": capability,
                    "adapterKind": "manual",
                    "manualTaskId": new_task_id,
                },
            )
            item = repository.load_item(conn, item_id)
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state="running"),
                correlation_id=correlation_id,
            )
            return {
                "task_id": new_task_id,
                "wait_started_at": str(task["created_at"]),
                "jeopardy_raised": False,
                "created": True,
                "skipped": False,
            }

        return _commit_and_publish(work)

    return create_manual_task


def _make_rollover_guard_manual(
    ctx: dict[str, Any], wait_started_at: str, jeopardy_raised: bool
) -> Callable[[StepContext], dict[str, Any]]:
    """The manual rollover guard (before every wait): elapsed is measured from
    the task's ``created_at`` (so the wall-clock budget survives rollover) and
    the cap is the delivered ``365d − elapsed − margin`` formula."""

    def guard(step_ctx: StepContext) -> dict[str, Any]:
        now = _now()
        started_at = _parse_iso(ctx.get("execution_started_at")) or now
        wait_started = _parse_iso(wait_started_at) or now
        elapsed_timeout = (now - wait_started).total_seconds()
        timeout_seconds = float(ctx["timeout_seconds"])
        jeopardy_after = ctx.get("jeopardy_after_seconds")
        if not jeopardy_raised and jeopardy_after is not None:
            needed = float(jeopardy_after) - elapsed_timeout
        else:
            needed = timeout_seconds - elapsed_timeout
        elapsed = (now - started_at).total_seconds()
        cap = DURABLE_LIMIT_DAYS * 86400.0 - elapsed - _margin_days() * 86400.0
        rollover = needed > cap or cap <= 0
        capped = min(max(needed, 0.0), cap) if cap > 0 else 0.0
        return {
            "rollover": rollover,
            "capped_wait": capped,
            "needed": needed,
            "expired": needed <= 0,
        }

    return guard


def _manual_phase_threshold(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    reentry: int,
    iteration: int,
    suffix: str,
    jeopardy_raised: bool,
) -> tuple[bool, dict[str, Any] | None]:
    """Handle an elapsed manual phase threshold (before a callback or after a
    callback timeout). Pre-jeopardy raises jeopardy (guarded) and returns
    ``(True, None)`` so the caller continues into the post-jeopardy phase;
    post-jeopardy falls out and returns the terminal result. A guarded step
    that sees a non-waiting item (completed/cancelled concurrently) produces no
    spurious event and returns a terminal no-op."""
    jeopardy_after = ctx.get("jeopardy_after_seconds")
    if not jeopardy_raised and jeopardy_after is not None:
        name = (
            f"raise-jeopardy{suffix}"
            if iteration == 1
            else f"raise-jeopardy{suffix}-{iteration}"
        )
        raised = context.step(_make_raise_jeopardy_manual(ctx), name=name)
        if raised.get("item_state") != "waiting":
            return False, {
                "status": "noop",
                "itemState": raised.get("item_state"),
            }
        return True, None
    return jeopardy_raised, _handle_manual_fallout(
        context, ctx, reason=MANUAL_TIMEOUT_REASON, reentry=reentry
    )


def _handle_manual_fallout(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    reason: str,
    reentry: int,
) -> dict[str, Any]:
    """The guarded manual fallout step, then the delivered operator wait."""
    result = context.step(
        _make_manual_fallout(ctx, reason), name=f"fallout{_suffix(reentry)}"
    )
    if result.get("skipped"):
        return {"status": "noop", "itemState": result.get("item_state")}
    return _wait_for_operator(context, ctx, reentry)


def _wait_manual(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    attempt: int,
    reentry: int,
    task_id: str,
    wait_started_at: str,
    jeopardy_raised: bool,
) -> dict[str, Any]:
    """The manual wait loop: rollover guard, callback wait (no polling), the
    jeopardy threshold, timeout fallout, and the control/result handling. The
    completion callback is the data-free ``{kind:"result", source:"manualTask"}``
    signal handled by the read-only ``finalize-manual-result`` step."""
    suffix = _suffix(reentry)
    iteration = 0
    while True:
        iteration += 1
        guard_name = (
            f"rollover-guard-manual{suffix}"
            if iteration == 1
            else f"rollover-guard-manual{suffix}-{iteration}"
        )
        guard = context.step(
            _make_rollover_guard_manual(ctx, wait_started_at, jeopardy_raised),
            name=guard_name,
        )
        needed = float(guard.get("needed", 0.0))
        capped = float(guard.get("capped_wait", 0.0))
        if guard.get("expired"):
            jeopardy_raised, terminal = _manual_phase_threshold(
                context,
                ctx,
                reentry=reentry,
                iteration=iteration,
                suffix=suffix,
                jeopardy_raised=jeopardy_raised,
            )
            if terminal is not None:
                return terminal
            continue
        if guard.get("rollover"):
            return _run_rollover_manual(
                context, ctx, reentry=reentry, jeopardy_raised=jeopardy_raised
            )

        callback_name = (
            f"wait-for-manual-task{suffix}"
            if iteration == 1
            else f"wait-for-manual-task{suffix}-{iteration}"
        )
        refresh_name = (
            f"refresh-callback{suffix}"
            if iteration == 1
            else f"refresh-callback{suffix}-{iteration}"
        )
        callback = context.create_callback(
            name=callback_name,
            config=CallbackConfig(
                timeout=Duration.from_seconds(math.ceil(max(1.0, capped)))
            ),
        )
        context.step(
            _make_update_callback(ctx, callback.callback_id), name=refresh_name
        )
        try:
            raw = callback.result()
        except CallbackTimeoutError:
            # The 1-year cap truncated the wait -> rollover, not a threshold
            # action; otherwise the phase threshold truly elapsed.
            if capped < needed - 1e-6:
                return _run_rollover_manual(
                    context, ctx, reentry=reentry, jeopardy_raised=jeopardy_raised
                )
            jeopardy_raised, terminal = _manual_phase_threshold(
                context,
                ctx,
                reentry=reentry,
                iteration=iteration,
                suffix=suffix,
                jeopardy_raised=jeopardy_raised,
            )
            if terminal is not None:
                return terminal
            continue
        except CallbackExternalError:
            return _handle_manual_fallout(
                context,
                ctx,
                reason="callback failed externally",
                reentry=reentry,
            )

        payload = _parse_callback_payload(raw)
        assert_no_secrets(payload.model_dump(), context="callback payload")
        logger.info(
            "manual callback received",
            extra={"kind": payload.kind, "itemId": ctx["item_id"]},
        )

        if payload.kind == "control":
            decision = domain.validate_control(
                payload.command,
                WAIT_FOR_COMPLETION,
                ctx["ponr_position"],
                False,
            )
            if not decision.accepted:
                logger.warning(
                    "invalid control command during manual wait (no-op + audit)",
                    extra={
                        "command": payload.command,
                        "reason": decision.reason,
                        "itemId": ctx["item_id"],
                    },
                )
                continue
            return _act_on_control_manual(
                context,
                ctx,
                payload.command,
                attempt=attempt,
                reentry=reentry,
                task_id=task_id,
                wait_started_at=wait_started_at,
                jeopardy_raised=jeopardy_raised,
            )

        # kind == "result": the data-free manual completion signal. The
        # command owns the completed transition and its single event; the
        # execution only re-reads the item state (read-only finalize).
        final = context.step(
            _make_finalize_manual_result(ctx), name=f"finalize-manual-result{suffix}"
        )
        if final.get("status") == "completed":
            return {"status": "completed"}
        return {"status": "noop", "itemState": final.get("item_state")}


def _act_on_control_manual(
    context: DurableContext,
    ctx: dict[str, Any],
    command: str,
    *,
    attempt: int,
    reentry: int,
    task_id: str,
    wait_started_at: str,
    jeopardy_raised: bool,
) -> dict[str, Any]:
    """Act on an accepted control command during the manual wait (the rule
    table already validated it against the execution's phase + PONR position)."""
    if command in ("cancel", "compensate"):
        return _run_compensation_manual(context, ctx, command=command, reentry=reentry)
    if command == "skip":
        return _run_skip_manual(context, ctx, reentry=reentry)
    if command == "amend":
        return _run_amend_manual(
            context,
            ctx,
            attempt=attempt,
            reentry=reentry,
            task_id=task_id,
            wait_started_at=wait_started_at,
            jeopardy_raised=jeopardy_raised,
        )
    return {"status": "noop"}


def _make_raise_jeopardy_manual(
    ctx: dict[str, Any],
) -> Callable[[StepContext], dict[str, Any]]:
    """Guarded manual jeopardy raise: only a still-waiting item not already in
    jeopardy gets the flag, the PlanJeopardyRaisedEvent outbox row and the
    ``jeopardyRaised`` audit (actor system, timer context)."""

    def raise_jeopardy(step_ctx: StepContext) -> dict[str, Any]:
        item_id = str(ctx["item_id"])
        correlation_id = str(ctx["correlation_id"])
        order_id = str(ctx["product_order_id"])

        def work(conn: Any) -> dict[str, Any]:
            item = repository.load_item(conn, item_id)
            if item is None:
                return {"raised": False, "jeopardy": False, "item_state": "missing"}
            state = str(item["state"])
            already = bool(item.get("jeopardy"))
            if state != "waiting" or already:
                return {"raised": False, "jeopardy": already, "item_state": state}
            repository.set_item_jeopardy(conn, item_id, jeopardy=True, raised_at=_now())
            item = repository.load_item(conn, item_id)
            assert item is not None
            _write_outbox(
                conn,
                events.jeopardy_raised_spec(item, reason="wait-timeout"),
                correlation_id=correlation_id,
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="jeopardyRaised",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"jeopardy": False},
                new_values={"jeopardy": True},
                context={
                    "reason": "wait-timeout",
                    "stepId": str(ctx["step_id"]),
                    "waitSeconds": ctx["wait_seconds"],
                },
            )
            return {"raised": True, "jeopardy": True, "item_state": state}

        return _commit_and_publish(work)

    return raise_jeopardy


def _make_manual_fallout(
    ctx: dict[str, Any], reason: str
) -> Callable[[StepContext], dict[str, Any]]:
    """Guarded manual fallout (one transaction): cancel the open manual task +
    ``manualTask`` audit, item ``waiting → fallout`` (``last_error`` redacted),
    the delivered fallout task, ``PlanItemFalloutEvent`` and the ``planItem``
    audit. A concurrent completion wins: rowstate != waiting is a no-op."""
    redacted = _redact(reason)

    def fallout(step_ctx: StepContext) -> dict[str, Any]:
        item_id = str(ctx["item_id"])
        correlation_id = str(ctx["correlation_id"])
        order_id = str(ctx["product_order_id"])

        def work(conn: Any) -> dict[str, Any]:
            item = repository.load_item(conn, item_id)
            if item is None:
                return {"skipped": True, "item_state": "missing"}
            state = str(item["state"])
            if state != "waiting":
                return {"skipped": True, "item_state": state}
            cursor = conn.execute(
                _GUARDED_ITEM_FALLOUT, ("fallout", redacted, item_id, "waiting")
            )
            if getattr(cursor, "rowcount", 0) == 0:
                item = repository.load_item(conn, item_id)
                return {
                    "skipped": True,
                    "item_state": str(item["state"]) if item is not None else "missing",
                }
            manual_task_id = item.get("manual_task_id")
            cancelled = repository.cancel_open_manual_task_for_item(conn, item_id)
            if cancelled and manual_task_id:
                audit.write(
                    conn,
                    entity_type="manualTask",
                    entity_id=str(manual_task_id),
                    action="stateChange",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=order_id,
                    old_values={"state": "open"},
                    new_values={"state": "cancelled"},
                    context={
                        "reason": "timeout",
                        "planItemId": item_id,
                        "capability": item.get("capability_name"),
                    },
                )
            item = repository.load_item(conn, item_id)
            assert item is not None
            task_payload: dict[str, Any] = {
                "stepId": str(ctx["step_id"]),
                "reason": redacted,
            }
            if item.get("capability_name"):
                task_payload["capability"] = str(item["capability_name"])
            if manual_task_id:
                task_payload["manualTaskId"] = str(manual_task_id)
            assert_no_secrets(task_payload, context="fallout payload")
            task_id = repository.insert_fallout_task(
                conn,
                plan_id=str(ctx["plan_id"]),
                item_id=item_id,
                product_order_id=order_id,
                service_order_id=str(ctx["service_order_id"]),
                failure_reason=redacted,
                failure_code=None,
                attempts=int(ctx["attempt"]),
                payload=task_payload,
            )
            task = repository.load_fallout_task(conn, task_id)
            assert task is not None
            _write_outbox(
                conn,
                events.item_fallout_spec(item, task),
                correlation_id=correlation_id,
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"state": "waiting"},
                new_values={"state": "fallout"},
                context={"failureReason": redacted},
            )
            return {"skipped": False, "task_id": task_id}

        return _commit_and_publish(work)

    return fallout


def _make_finalize_manual_result(
    ctx: dict[str, Any],
) -> Callable[[StepContext], dict[str, Any]]:
    """Read-only finalize: reads the item state and returns completed/noop
    without any write, event or audit (the completion command owns the
    transition and its single event — design §7.2/§8.2)."""

    def finalize(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> dict[str, Any]:
            item = repository.load_item(conn, str(ctx["item_id"]))
            state = str(item["state"]) if item is not None else "missing"
            return {
                "status": "completed" if state == "completed" else "noop",
                "item_state": state,
            }

        return _commit_and_publish(work)

    return finalize


def _make_skip_manual(ctx: dict[str, Any]) -> Callable[[StepContext], dict[str, Any]]:
    """Guarded manual skip: conditional ``waiting → skipped``, cancel the open
    manual task + ``manualTask`` audit, item audit and one outbox event. With
    no open task (already completed/cancelled) the cancel is a guarded no-op."""

    def skip(step_ctx: StepContext) -> dict[str, Any]:
        item_id = str(ctx["item_id"])
        correlation_id = str(ctx["correlation_id"])
        order_id = str(ctx["product_order_id"])

        def work(conn: Any) -> dict[str, Any]:
            item = repository.load_item(conn, item_id)
            if item is None:
                return {"skipped": True, "item_state": "missing"}
            state = str(item["state"])
            if state != "waiting":
                return {"skipped": True, "item_state": state}
            cursor = conn.execute(_GUARDED_ITEM_STATE, ("skipped", item_id, "waiting"))
            if getattr(cursor, "rowcount", 0) == 0:
                item = repository.load_item(conn, item_id)
                return {
                    "skipped": True,
                    "item_state": str(item["state"]) if item is not None else "missing",
                }
            manual_task_id = item.get("manual_task_id")
            cancelled = repository.cancel_open_manual_task_for_item(conn, item_id)
            if cancelled and manual_task_id:
                audit.write(
                    conn,
                    entity_type="manualTask",
                    entity_id=str(manual_task_id),
                    action="stateChange",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=order_id,
                    old_values={"state": "open"},
                    new_values={"state": "cancelled"},
                    context={
                        "reason": "skip",
                        "planItemId": item_id,
                        "capability": item.get("capability_name"),
                    },
                )
            item = repository.load_item(conn, item_id)
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state="waiting"),
                correlation_id=correlation_id,
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"state": "waiting"},
                new_values={"state": "skipped"},
            )
            return {"skipped": False, "status": "skipped"}

        return _commit_and_publish(work)

    return skip


def _run_skip_manual(
    context: DurableContext, ctx: dict[str, Any], *, reentry: int
) -> dict[str, Any]:
    result = context.step(_make_skip_manual(ctx), name=f"skip{_suffix(reentry)}")
    if result.get("skipped"):
        return {"status": "noop", "itemState": result.get("item_state")}
    return {"status": "skipped"}


def _run_compensation_manual(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    command: str,
    reentry: int,
) -> dict[str, Any]:
    """Pre-PONR cancel/compensate for a manual item: the delivered compensation
    steps in reverse order, then ``compensate-finalize{suffix}`` which in one
    transaction cancels the open manual task and moves the item
    ``waiting → compensated|cancelled`` (guarded: an already-terminal item is
    a no-op with no event/audit)."""
    suffix = _suffix(reentry)
    compensations = list(ctx.get("compensations") or [])
    ran = False
    for comp in reversed(compensations):
        context.step(
            _make_compensate_step(ctx, comp), name=f"compensate-{comp['step_id']}"
        )
        ran = True
    result = context.step(
        _make_compensation_finalize_manual(ctx, ran, command=command),
        name=f"compensate-finalize{suffix}",
    )
    if result.get("finalized"):
        return {"status": str(result.get("status"))}
    return {"status": "noop", "itemState": result.get("item_state")}


def _make_compensation_finalize_manual(
    ctx: dict[str, Any], ran: bool, command: str
) -> Callable[[StepContext], dict[str, Any]]:
    def finalize(step_ctx: StepContext) -> dict[str, Any]:
        item_id = str(ctx["item_id"])
        correlation_id = str(ctx["correlation_id"])
        order_id = str(ctx["product_order_id"])
        target = "compensated" if ran else "cancelled"

        def work(conn: Any) -> dict[str, Any]:
            item = repository.load_item(conn, item_id)
            if item is None:
                return {"finalized": False, "item_state": "missing"}
            state = str(item["state"])
            if state != "waiting":
                return {"finalized": False, "item_state": state}
            cursor = conn.execute(_GUARDED_ITEM_STATE, (target, item_id, "waiting"))
            if getattr(cursor, "rowcount", 0) == 0:
                item = repository.load_item(conn, item_id)
                return {
                    "finalized": False,
                    "item_state": str(item["state"]) if item is not None else "missing",
                }
            manual_task_id = item.get("manual_task_id")
            cancelled = repository.cancel_open_manual_task_for_item(conn, item_id)
            if cancelled and manual_task_id:
                audit.write(
                    conn,
                    entity_type="manualTask",
                    entity_id=str(manual_task_id),
                    action="stateChange",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=order_id,
                    old_values={"state": "open"},
                    new_values={"state": "cancelled"},
                    context={"reason": command, "planItemId": item_id},
                )
            item = repository.load_item(conn, item_id)
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state="waiting"),
                correlation_id=correlation_id,
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"state": "waiting"},
                new_values={"state": target},
            )
            return {"finalized": True, "status": target}

        return _commit_and_publish(work)

    return finalize


def _make_refresh_manual_task(
    ctx: dict[str, Any],
) -> Callable[[StepContext], dict[str, Any]]:
    """The amend re-entry's characteristics refresh on the open manual task
    (assert_no_secrets before the write; no new task, no event; rowcount 0 is
    a no-op when there is no open task)."""

    def refresh(step_ctx: StepContext) -> dict[str, Any]:
        characteristics = list(ctx["payload"].get("serviceCharacteristic") or [])
        assert_no_secrets(
            {"characteristics": characteristics},
            context="manual task characteristics",
        )

        def work(conn: Any) -> dict[str, Any]:
            updated = repository.update_open_manual_task_characteristics(
                conn,
                str(ctx["item_id"]),
                characteristics=characteristics,
            )
            return {"updated": updated}

        return _commit_and_publish(work)

    return refresh


def _run_amend_manual(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    attempt: int,
    reentry: int,
    task_id: str,
    wait_started_at: str,
    jeopardy_raised: bool,
) -> dict[str, Any]:
    """Amend while waiting: re-run ``load-context`` against the amended plan
    (pinned routing kept, fresh payload/characteristics), refresh the
    fingerprint/input values as delivered, refresh the open task's
    characteristics, then re-enter the wait with ``reentry+1`` (same task,
    same ``wait_started_at``, same jeopardy flag)."""
    next_reentry = reentry + 1
    suffix = _suffix(next_reentry)
    fresh = context.step(
        _make_load_context(
            str(ctx["item_id"]),
            int(ctx["execution_generation"]),
            attempt,
            str(ctx["execution_name"]),
            str(ctx["execution_arn"]),
        ),
        name=f"load-context-amend{suffix}",
    )
    if fresh.get("item_state") in domain.ITEM_TERMINAL_STATES:
        return {"status": "noop", "itemState": fresh.get("item_state")}
    fingerprint = fresh.get("current_fingerprint")
    input_values = fresh.get("current_input_values")
    if isinstance(fingerprint, str) and fingerprint:
        context.step(
            _make_update_input_fingerprint(fresh, fingerprint, input_values),
            name=f"refresh-input-fingerprint{suffix}",
        )
    context.step(_make_refresh_manual_task(fresh), name=f"refresh-manual-task{suffix}")
    return _wait_manual(
        context,
        fresh,
        attempt=attempt,
        reentry=next_reentry,
        task_id=task_id,
        wait_started_at=wait_started_at,
        jeopardy_raised=jeopardy_raised,
    )


def _run_rollover_manual(
    context: DurableContext,
    ctx: dict[str, Any],
    *,
    reentry: int,
    jeopardy_raised: bool,
) -> dict[str, Any]:
    """``rollover-manual``: persist the manual resume state, bump the
    generation, self-invoke g+1 and finish ``rolled_over`` (the open manual
    task is reused on resume — no second task or waiting event)."""
    result = context.step(
        _make_rollover_manual(ctx, jeopardy_raised),
        name=f"rollover-manual{_suffix(reentry)}",
    )
    return {"status": "rolled_over", "next_generation": result.get("next_generation")}


def _make_rollover_manual(
    ctx: dict[str, Any], jeopardy_raised: bool
) -> Callable[[StepContext], dict[str, Any]]:
    def rollover(step_ctx: StepContext) -> dict[str, Any]:
        item_id = str(ctx["item_id"])
        correlation_id = str(ctx["correlation_id"])
        order_id = str(ctx["product_order_id"])
        new_generation = int(ctx["execution_generation"]) + 1
        attempt = int(ctx["attempt"])
        resume_state: dict[str, Any] = {
            "phase": "wait-for-manual-task",
            "stepId": str(ctx["step_id"]),
            "savedAt": _now().isoformat(),
            "jeopardyRaised": bool(jeopardy_raised),
        }

        def work(conn: Any) -> dict[str, Any]:
            before = repository.load_item(conn, item_id)
            previous = str(before["state"]) if before is not None else "waiting"
            repository.update_item_rollover(
                conn,
                item_id,
                resume_state=resume_state,
                execution_generation=new_generation,
                started_execution_generation=new_generation,
            )
            repository.update_item_state(conn, item_id, state="rolled_over")
            item = repository.load_item(conn, item_id)
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state=previous),
                correlation_id=correlation_id,
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"state": previous},
                new_values={"state": "rolled_over"},
            )
            return {"next_generation": new_generation}

        _commit_and_publish(work)

        # Self-invoke at the qualified alias with the fresh execution name (the
        # execution role holds lambda:InvokeFunction on itself). A lost
        # self-invoke is absorbed — the sweeper reconciles it.
        arn = deps.plan_item_function_arn()
        execution_name = f"{item_id}-g{new_generation}-a{attempt}"
        payload = json.dumps(
            {
                "planItemId": item_id,
                "executionGeneration": new_generation,
                "attempt": attempt,
            }
        ).encode("utf-8")
        try:
            deps.get_lambda_client().invoke(
                FunctionName=arn,
                InvocationType="Event",
                DurableExecutionName=execution_name,
                Payload=payload,
            )
        except Exception as exc:  # noqa: BLE001 — the sweeper reconciles a
            # lost self-invoke (the state guard + execution name make it safe).
            logger.warning(
                "manual rollover self-invoke failed; absorbed (the sweeper reconciles)",
                extra={"itemId": item_id, "failure": type(exc).__name__},
            )
        return {"next_generation": new_generation}

    return rollover


# --------------------------------------------------------------------------
# invoke-system
# --------------------------------------------------------------------------


def _make_invoke_system(
    ctx: dict[str, Any],
    callback_id: str | None,
    attempt: int,
    reentry: int,
) -> Callable[[StepContext], dict[str, Any]]:
    """The ``invoke-system`` step: ``POST {hub}/invoke`` with the idempotency
    key ``<planItemId>-a<attempt>`` (plus a ``-r<reentry>`` suffix on a re-run
    so an amend/retry re-invoke is a **distinct** hub call — the hub would
    otherwise replay the original result for the same key), the correlation id
    and (callback/poll mode) the ``callbackId``. Persists ``external_ref`` +
    ``callback_id`` — ``assert_no_secrets`` runs **before** ``external_refs`` is
    persisted (TM-ORCH-06).

    **The durable step-retry layer (ADR-0020 decision 5):** a **retryable**
    failure (the hub's ``error.retryable`` and the code not in the pattern's
    ``nonRetryableErrors``) raises :class:`RetryableInvokeError`, which the
    step's ``StepConfig.retry_strategy`` retries per the pattern's ``retryPolicy``
    — the first retry layer. A **non-retryable** failure returns the failed
    result (no raise) and goes straight to fallout. Layered, never doubled."""

    def invoke_system(step_ctx: StepContext) -> dict[str, Any]:
        hub = deps.get_hub_client()
        idempotency_key = f"{ctx['item_id']}-a{attempt}"
        if reentry > 0:
            idempotency_key = f"{idempotency_key}-r{reentry}"
        result = hub.invoke(
            system_id=str(ctx["system"]),
            operation=str(ctx["operation"]),
            payload=dict(ctx["payload"]),
            idempotency_key=idempotency_key,
            correlation_id=str(ctx["correlation_id"]),
            callback_id=callback_id,
        )
        if result.status == "failed" and _is_retryable_failure(result, ctx):
            error = result.error
            raise RetryableInvokeError(
                code=error.code if error else None,
                message=error.message if error else "invoke failed",
            )
        external_refs: dict[str, Any] = {}
        if result.external_ref:
            external_refs["externalRef"] = result.external_ref
        if result.data:
            external_refs["data"] = result.data
        # TM-ORCH-06: assert_no_secrets BEFORE persisting external_refs.
        assert_no_secrets(external_refs, context="external_refs")

        def work(conn: Any) -> None:
            if external_refs:
                repository.update_item_external_refs(
                    conn, str(ctx["item_id"]), external_refs=external_refs
                )
            if callback_id is not None:
                repository.update_item_callback(
                    conn, str(ctx["item_id"]), callback_id=callback_id
                )

        _commit_and_publish(work)
        return {
            "status": result.status,
            "external_ref": result.external_ref,
            "data": result.data,
            "error": result.error.__dict__ if result.error else None,
        }

    return invoke_system


def _is_retryable_failure(result: Any, ctx: dict[str, Any]) -> bool:
    """A failed invoke is retryable when the hub classifies it retryable **and**
    its code is not in the pattern's ``nonRetryableErrors`` (the design's
    RetryPolicy field; ``nonRetryable`` accepted as a fallback)."""
    error = result.error
    if error is None or not error.retryable:
        return False
    retry_policy = ctx.get("retry_policy") or {}
    non_retryable = set(
        retry_policy.get("nonRetryableErrors") or retry_policy.get("nonRetryable") or []
    )
    return error.code not in non_retryable


def _result_to_invoke_result(payload: ResultCallback) -> dict[str, Any]:
    return {
        "status": "failed" if payload.error else "completed",
        "external_ref": payload.externalRef,
        "data": payload.data,
        "error": payload.error,
    }


# --------------------------------------------------------------------------
# Failure handling: retry / fallout
# --------------------------------------------------------------------------


def _handle_failure(
    context: DurableContext,
    ctx: dict[str, Any],
    invoke_result: dict[str, Any],
    reentry: int,
) -> dict[str, Any]:
    """A failed invoke that has reached the fallout layer. The durable
    step-retry layer (ADR-0020 decision 5) has already retried a retryable
    failure per the pattern's ``retryPolicy`` — exhausted retries surface as
    ``StepError`` (mapped to a failed result by :func:`_invoke_and_wait`) — so
    what reaches here is a **non-retryable** failure or exhausted retries →
    straight to fallout (layered, never doubled)."""
    error = invoke_result.get("error") or {}
    return _handle_fallout(
        context, ctx, str(error.get("message", "invoke failed")), reentry
    )


def _handle_fallout(
    context: DurableContext, ctx: dict[str, Any], reason: str, reentry: int
) -> dict[str, Any]:
    """``fallout`` (item → fallout, last_error redacted, INSERT fallout task,
    outbox PlanItemFalloutEvent — one transaction), then ``wait-for-operator``."""
    context.step(_make_fallout(ctx, reason), name=f"fallout{_suffix(reentry)}")
    return _wait_for_operator(context, ctx, reentry)


def _make_fallout(
    ctx: dict[str, Any], reason: str
) -> Callable[[StepContext], dict[str, Any]]:
    def fallout(step_ctx: StepContext) -> dict[str, Any]:
        redacted = _redact(reason)

        def work(conn: Any) -> dict[str, Any]:
            before = repository.load_item(conn, str(ctx["item_id"]))
            previous = str(before["state"]) if before is not None else "running"
            repository.update_item_state(
                conn, str(ctx["item_id"]), state="fallout", last_error=redacted
            )
            item = repository.load_item(conn, str(ctx["item_id"]))
            assert item is not None
            task_payload = {"stepId": ctx["step_id"], "reason": redacted}
            assert_no_secrets(task_payload, context="fallout payload")
            task_id = repository.insert_fallout_task(
                conn,
                plan_id=str(ctx["plan_id"]),
                item_id=str(ctx["item_id"]),
                product_order_id=str(ctx["product_order_id"]),
                service_order_id=str(ctx["service_order_id"]),
                failure_reason=redacted,
                failure_code=None,
                attempts=int(ctx["attempt"]),
                payload=task_payload,
            )
            task = repository.load_fallout_task(conn, task_id)
            assert task is not None
            _write_outbox(
                conn,
                events.item_fallout_spec(item, task),
                correlation_id=str(ctx["correlation_id"]),
            )
            # add-entity-audit-trail: the transition into fallout (the actual
            # committed prior state → fallout), in this same transaction.
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=str(ctx["item_id"]),
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=str(ctx["correlation_id"]),
                order_id=str(ctx["product_order_id"]),
                old_values={"state": previous},
                new_values={"state": "fallout"},
                context={"failureReason": redacted},
            )
            return task

        return _commit_and_publish(work)

    return fallout


def _redact(text: str) -> str:
    """A redacted failure reason (never carries a secret; the envelope guard is
    the backstop)."""
    return text[:500]


# --------------------------------------------------------------------------
# wait-for-operator
# --------------------------------------------------------------------------


def _wait_for_operator(
    context: DurableContext, ctx: dict[str, Any], reentry: int
) -> dict[str, Any]:
    """``wait-for-operator`` — a long wait for the operator's control callback
    (the rollover guard applies). ``retry`` → re-run from the failed step;
    ``skip`` → skip; ``compensate``/``cancel`` → the saga (pre-PONR only).

    **RC-2 (m-1209):** a **rejected** control command (or a stray result
    callback) is a no-op + audit and **re-enters the wait** with a fresh
    callback id (the rollover guard applies) — it does NOT end the execution.
    Ending it would leave the item with a stale ``callback_id`` that the API
    retry path sends to a closed execution (delivery absorbed) — bricking the
    item, since the sweeper only reconciles ``execution_arn``-null starts. The
    fresh callback id is persisted, so the recovery path (the operator's next
    command) reaches the live wait. Wait timeout → the failure is finalized
    (item → failed)."""
    suffix = _suffix(reentry)
    operator_window = float(ctx["timeout_seconds"])
    iteration = 0
    while True:
        iteration += 1
        # The rollover guard applies to the initial wait AND every re-entry.
        guard_name = (
            f"rollover-guard-operator{suffix}"
            if iteration == 1
            else f"rollover-guard-operator-reentry-{iteration}"
        )
        guard = context.step(
            _make_rollover_guard(ctx, operator_window), name=guard_name
        )
        if guard.get("rollover"):
            return _run_rollover(context, ctx)
        capped = float(guard.get("capped_wait", operator_window))

        if iteration == 1:
            callback = context.create_callback(
                name=f"wait-for-operator{suffix}",
                config=CallbackConfig(timeout=Duration.from_seconds(capped)),
            )
            context.step(
                _make_update_callback(ctx, callback.callback_id),
                name=f"refresh-callback{suffix}",
            )
        else:
            # Re-entry: a fresh callback id (the previous one was consumed by
            # the mis-sequenced command), persisted so the recovery path reaches
            # this live wait.
            callback = context.create_callback(
                name=f"wait-for-operator-{iteration}",
                config=CallbackConfig(timeout=Duration.from_seconds(capped)),
            )
            context.step(
                _make_update_callback(ctx, callback.callback_id),
                name=f"refresh-callback-operator-{iteration}",
            )

        try:
            raw = callback.result()
        except CallbackTimeoutError:
            # The operator window expired with no action → finalize the failure.
            context.step(_make_finalize_failed(ctx), name=f"finalize-failed{suffix}")
            return {"status": "failed"}
        except CallbackExternalError:
            context.step(_make_finalize_failed(ctx), name=f"finalize-failed{suffix}")
            return {"status": "failed"}

        payload = _parse_callback_payload(raw)
        assert_no_secrets(payload.model_dump(), context="callback payload")
        if payload.kind != "control":
            # A stray result callback during the operator wait — no-op + audit,
            # then RE-ENTER (do not end the execution; RC-2).
            logger.warning(
                "result callback during operator wait (no-op + re-enter)",
                extra={"itemId": ctx["item_id"]},
            )
            continue

        decision = domain.validate_control(
            payload.command,
            WAIT_FOR_OPERATOR,
            ctx["ponr_position"],
            False,
        )
        if not decision.accepted:
            # No-op + audit, never a state change; RE-ENTER the wait with a
            # fresh callback id (RC-2) — do not end the execution.
            logger.warning(
                "invalid control command during operator wait (no-op + audit + re-enter)",
                extra={"command": payload.command, "reason": decision.reason},
            )
            continue

        if payload.command == "retry":
            return _run_retry(context, ctx, reentry)
        if payload.command == "skip":
            context.step(_make_skip(ctx), name=f"skip{suffix}")
            return {"status": "skipped"}
        if payload.command in ("cancel", "compensate"):
            return _run_compensation(context, ctx)
        return {"status": "noop"}


# --------------------------------------------------------------------------
# Terminal steps: complete-item, skip, finalize-failed
# --------------------------------------------------------------------------


def _make_complete_item(ctx: dict[str, Any]) -> Callable[[StepContext], dict[str, Any]]:
    """The ``complete-item`` step (add-four-date-model, task 3.8): inside the
    named step and one DSQL transaction it records ``actual_date = now`` (the
    clock is read inside the step), ``forecast_date = actual_date``, the SLA
    basis (recomputed when null), ``derived_status = 'complete'``, clears the
    At-Risk/Overdue/jeopardy flags, and writes the outbox rows —
    ``PlanItemStateChangeEvent(completed)`` (unchanged),
    ``PlanMilestoneReachedEvent`` for a named step (unchanged),
    ``PlanItemDateChangeEvent`` (always on completion),
    ``PlanItemAtRiskClearedEvent`` (reason ``completed``) when the item was
    At-Risk and ``PlanJeopardyClearedEvent`` when the effective jeopardy flag
    flipped. The whole write is inside the checkpointed named step, so a
    replay returns the recorded result and writes nothing twice; the step
    result carries the actual date only."""

    def complete_item(step_ctx: StepContext) -> dict[str, Any]:
        crossed = bool(ctx["ponr"])

        def work(conn: Any) -> dict[str, Any]:
            now = _now()  # the clock is read INSIDE the step (replay-safe)
            item_id = str(ctx["item_id"])
            correlation_id = str(ctx["correlation_id"])
            before = repository.load_item(conn, item_id)
            assert before is not None

            repository.update_item_state(
                conn, item_id, state="completed", past_ponr=crossed
            )
            facts = record_completion(conn, before, now=now)
            item = repository.load_item(conn, item_id)
            assert item is not None

            _write_outbox(
                conn,
                events.item_state_change_spec(
                    item, previous_state="running", past_ponr=crossed
                ),
                correlation_id=correlation_id,
            )
            # add-entity-audit-trail (design › Workflows 1 / hook table): the
            # item's running → completed transition — the spec scenario "An
            # item completion is auditable". Actor = component/``system`` (the
            # durable execution has no JWT), correlation id from the execution
            # ctx, order id from the item's product order. In this same
            # transaction (no new durable step).
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=str(ctx["product_order_id"]),
                old_values={"state": "running"},
                new_values={"state": "completed"},
            )
            # The milestone rule (D13/m-1104): a named step publishes exactly
            # one PlanMilestoneReachedEvent naming the milestone.
            for spec in events.milestone_specs_for_completion(item):
                _write_outbox(conn, spec, correlation_id=correlation_id)
            # add-four-date-model: completion always changes the actual and
            # forecast dates (forecast_date = actual_date), so one
            # PlanItemDateChangeEvent carries the post-change dates.
            _write_outbox(
                conn,
                events.item_date_change_spec(item),
                correlation_id=correlation_id,
            )
            if facts.was_at_risk:
                _write_outbox(
                    conn,
                    events.item_at_risk_cleared_spec(item, reason="completed"),
                    correlation_id=correlation_id,
                )
            # RC-3 (m-1210): clear jeopardy on recovery — an item that was in
            # jeopardy and now completes is recovered, so its flag clears (with
            # a PlanJeopardyClearedEvent) only when the effective flag flipped.
            # The coordinator's roll-up then drops the plan + order-status
            # jeopardy flags naturally (they derive from the item rows). Spec:
            # "Jeopardy clears on recovery".
            if facts.was_in_jeopardy:
                reason = facts.jeopardy_clear_reason
                _write_outbox(
                    conn,
                    events.jeopardy_cleared_spec(item, reason=reason),
                    correlation_id=correlation_id,
                )
                # add-entity-audit-trail: the recovery clears the jeopardy flag
                # — a jeopardy change, so it produces an entry (actor =
                # component/``system``, no human named).
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=item_id,
                    action="jeopardyCleared",
                    actor=audit.system_actor(),
                    correlation_id=correlation_id,
                    order_id=str(ctx["product_order_id"]),
                    old_values={"jeopardy": True},
                    new_values={"jeopardy": False},
                    context={"reason": reason},
                )
            return {"status": "completed", "actualDate": now.isoformat()}

        return _commit_and_publish(work)

    return complete_item


def _make_skip(ctx: dict[str, Any]) -> Callable[[StepContext], dict[str, Any]]:
    def skip(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> None:
            # RC-8 (m-1215): previousState is the item's ACTUAL committed prior
            # state — ``fallout`` when skipped from the operator wait, but
            # ``running``/``waiting`` when the rule table accepts skip in
            # wait-for-completion (pre-PONR). Reading the row keeps the event
            # consistent with the table (the projections fed by events must not
            # disagree with the committed state).
            before = repository.load_item(conn, str(ctx["item_id"]))
            previous = str(before["state"]) if before is not None else "fallout"
            repository.update_item_state(conn, str(ctx["item_id"]), state="skipped")
            item = repository.load_item(conn, str(ctx["item_id"]))
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state=previous),
                correlation_id=str(ctx["correlation_id"]),
            )
            # add-entity-audit-trail: the item's skip transition (the actual
            # committed prior state → skipped), in this same transaction.
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=str(ctx["item_id"]),
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=str(ctx["correlation_id"]),
                order_id=str(ctx["product_order_id"]),
                old_values={"state": previous},
                new_values={"state": "skipped"},
            )

        _commit_and_publish(work)
        return {"status": "skipped"}

    return skip


def _make_finalize_failed(
    ctx: dict[str, Any],
) -> Callable[[StepContext], dict[str, Any]]:
    def finalize_failed(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> None:
            repository.update_item_state(
                conn,
                str(ctx["item_id"]),
                state="failed",
                last_error="operator window expired",
            )
            item = repository.load_item(conn, str(ctx["item_id"]))
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state="fallout"),
                correlation_id=str(ctx["correlation_id"]),
            )
            # add-entity-audit-trail: the operator-window-expired transition
            # (fallout → failed), in this same transaction.
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=str(ctx["item_id"]),
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=str(ctx["correlation_id"]),
                order_id=str(ctx["product_order_id"]),
                old_values={"state": "fallout"},
                new_values={"state": "failed"},
            )

        _commit_and_publish(work)
        return {"status": "failed"}

    return finalize_failed


def _make_retry_item(
    ctx: dict[str, Any], new_attempt: int
) -> Callable[[StepContext], dict[str, Any]]:
    def retry_item(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> None:
            # This leg runs INSIDE the still-live execution (the operator's
            # retry landed as a control callback), so the execution stamp is
            # kept — clearing it would make the sweeper read a running item
            # with a null stamp as an unconfirmed start and re-invoke a second
            # named execution while this one self-heals (repository.retry_item).
            repository.retry_item(
                conn,
                str(ctx["item_id"]),
                attempt=new_attempt,
                clear_execution_stamp=False,
            )

        _commit_and_publish(work)
        return {"status": "retry", "attempt": new_attempt}

    return retry_item


def _make_update_callback(
    ctx: dict[str, Any], callback_id: str
) -> Callable[[StepContext], dict[str, Any]]:
    def update_callback(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> None:
            repository.update_item_callback(
                conn, str(ctx["item_id"]), callback_id=callback_id
            )

        _commit_and_publish(work)
        return {"callback_id": callback_id}

    return update_callback


# --------------------------------------------------------------------------
# jeopardy
# --------------------------------------------------------------------------


def _make_raise_jeopardy(
    ctx: dict[str, Any],
) -> Callable[[StepContext], dict[str, Any]]:
    def raise_jeopardy(step_ctx: StepContext) -> dict[str, Any]:
        def work(conn: Any) -> None:
            # The prior flag state (a re-entered wait can time out again on an
            # item already in jeopardy — the entry records what actually
            # changed).
            before = repository.load_item(conn, str(ctx["item_id"]))
            repository.set_item_jeopardy(
                conn, str(ctx["item_id"]), jeopardy=True, raised_at=_now()
            )
            item = repository.load_item(conn, str(ctx["item_id"]))
            assert item is not None
            _write_outbox(
                conn,
                events.jeopardy_raised_spec(item, reason="wait-timeout"),
                correlation_id=str(ctx["correlation_id"]),
            )
            # add-entity-audit-trail (design › Workflows 6, wait-timeout row;
            # TEST-AUD-1/m-2106): the durable wait-timeout raise is a jeopardy
            # change, so it produces an entry — actor = component/``system``
            # (no human named), context = the timer context (the wait that
            # expired) — in this same transaction (no new durable step, the
            # m-2087/m-2093 pattern).
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=str(ctx["item_id"]),
                action="jeopardyRaised",
                actor=audit.system_actor(),
                correlation_id=str(ctx["correlation_id"]),
                order_id=str(ctx["product_order_id"]),
                old_values={
                    "jeopardy": bool(before.get("jeopardy")) if before else False
                },
                new_values={"jeopardy": True},
                context={
                    "reason": "wait-timeout",
                    "stepId": str(ctx["step_id"]),
                    "waitSeconds": ctx["wait_seconds"],
                },
            )

        _commit_and_publish(work)
        return {"jeopardy": True}

    return raise_jeopardy


# --------------------------------------------------------------------------
# polling fallback
# --------------------------------------------------------------------------


def _run_polling(
    context: DurableContext,
    ctx: dict[str, Any],
    reentry: int,
    external_ref: str | None,
) -> dict[str, Any]:
    """``poll-for-completion`` — ``wait_for_condition`` against the hub
    ``/poll`` at the operation's ``pollInterval`` until the step ``timeout``.
    ``confirmed`` → complete; ``failed``/timeout → fallout.

    The poll correlates on the invoke result's ``externalRef`` (RC-1) — falling
    back to the item's persisted ``external_refs`` when the invoke did not
    return one; with neither, the work cannot be correlated and the item falls
    out with a clear reason (the hub's ``PollRequest.externalRef`` is
    ``minLength: 1``)."""
    suffix = _suffix(reentry)
    poll_interval = float(ctx["poll_interval"])
    timeout_seconds = float(ctx["timeout_seconds"])
    max_attempts = max(1, int(timeout_seconds // poll_interval))

    # Resolve the external ref to poll on (RC-1): the invoke result's ref, else
    # the item's persisted external_refs.
    ref = external_ref
    if not ref:

        def load_refs(conn: Any) -> dict[str, Any]:
            item = repository.load_item(conn, str(ctx["item_id"]))
            return (item or {}).get("external_refs") or {}

        persisted = _commit_and_publish(load_refs)
        persisted_ref = persisted.get("externalRef")
        ref = str(persisted_ref) if persisted_ref else None
    if not ref:
        return _handle_fallout(
            context, ctx, "no external ref to poll (invoke returned none)", reentry
        )

    initial_state = {"status": "pending", "attempts": 0, "data": None, "error": None}

    def check(
        state: dict[str, Any], check_ctx: WaitForConditionCheckContext
    ) -> dict[str, Any]:
        hub = deps.get_hub_client()
        result = hub.poll(
            system_id=str(ctx["system"]),
            operation=str(ctx["operation"]),
            external_ref=str(ref),
            correlation_id=str(ctx["correlation_id"]),
        )
        return {
            "status": result.status,
            "attempts": int(state.get("attempts", 0)) + 1,
            "data": result.data,
            "error": result.error.__dict__ if result.error else None,
        }

    def should_continue(state: dict[str, Any]) -> bool:
        return state.get("status") == "pending"

    strategy = create_wait_strategy(
        WaitStrategyConfig(
            should_continue_polling=should_continue,
            max_attempts=max_attempts,
            initial_delay=Duration.from_seconds(poll_interval),
            max_delay=Duration.from_seconds(poll_interval),
            backoff_rate=1.0,
        )
    )
    try:
        final_state = context.wait_for_condition(
            check,
            WaitForConditionConfig(wait_strategy=strategy, initial_state=initial_state),
            name=f"poll-for-completion{suffix}",
        )
    except WaitForConditionError:
        return _handle_fallout(
            context, ctx, "polling exhausted (step timeout)", reentry
        )

    status = final_state.get("status")
    if status == "confirmed":
        context.step(_make_complete_item(ctx), name=f"complete-item{suffix}")
        return {"status": "completed"}
    return _handle_fallout(context, ctx, "polling reported failure", reentry)


# --------------------------------------------------------------------------
# the compensation saga
# --------------------------------------------------------------------------


def _run_compensation(context: DurableContext, ctx: dict[str, Any]) -> dict[str, Any]:
    """The saga: the pattern's compensation steps as **named steps
    ``compensate-<stepId>``, in reverse order** of the completed forward steps,
    each an idempotent hub invoke keyed ``<planItemId>-a<attempt>-comp-
    <stepId>``; then item → ``compensated``/``cancelled`` + outbox.

    **RC-5 (m-1212):** the terminal state update + outbox write run **inside a
    named durable step** (``compensate-finalize``), like every other terminal
    path — a replay after the commit returns the checkpointed result instead of
    re-running the transaction and inserting a second outbox row with a new
    eventId (which consumers could not dedupe)."""
    compensations = list(ctx.get("compensations") or [])
    ran = False
    for comp in reversed(compensations):
        context.step(
            _make_compensate_step(ctx, comp), name=f"compensate-{comp['step_id']}"
        )
        ran = True
    # The terminal write is a durable step (RC-5) — no duplicate events on replay.
    context.step(_make_compensation_finalize(ctx, ran), name="compensate-finalize")
    return {"status": "compensated" if ran else "cancelled"}


def _make_compensation_finalize(
    ctx: dict[str, Any], ran: bool
) -> Callable[[StepContext], dict[str, Any]]:
    def finalize(step_ctx: StepContext) -> dict[str, Any]:
        target = "compensated" if ran else "cancelled"

        def work(conn: Any) -> None:
            before = repository.load_item(conn, str(ctx["item_id"]))
            previous = str(before["state"]) if before is not None else "running"
            repository.update_item_state(conn, str(ctx["item_id"]), state=target)
            item = repository.load_item(conn, str(ctx["item_id"]))
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state="running"),
                correlation_id=str(ctx["correlation_id"]),
            )
            # add-entity-audit-trail: the saga's outcome transition (the actual
            # committed prior state → compensated/cancelled), in this same
            # transaction.
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=str(ctx["item_id"]),
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=str(ctx["correlation_id"]),
                order_id=str(ctx["product_order_id"]),
                old_values={"state": previous},
                new_values={"state": target},
            )

        _commit_and_publish(work)
        return {"status": target}

    return finalize


def _make_compensate_step(
    ctx: dict[str, Any], comp: dict[str, Any]
) -> Callable[[StepContext], dict[str, Any]]:
    def compensate(step_ctx: StepContext) -> dict[str, Any]:
        hub = deps.get_hub_client()
        result = hub.invoke(
            system_id=str(comp.get("system") or ctx["system"]),
            operation=str(comp["operation"]),
            payload=dict(ctx["payload"]),
            idempotency_key=f"{ctx['item_id']}-a{ctx['attempt']}-comp-{comp['step_id']}",
            correlation_id=str(ctx["correlation_id"]),
        )
        return {"status": result.status, "step_id": comp["step_id"]}

    return compensate


# --------------------------------------------------------------------------
# the rollover guard + rollover
# --------------------------------------------------------------------------


def _make_rollover_guard(
    ctx: dict[str, Any], needed_wait: float
) -> Callable[[StepContext], dict[str, Any]]:
    """The rollover guard (before each wait): ``cap = 365d − elapsed − margin``.
    If the wait the step needs would exceed ``cap``, roll over instead of
    waiting. ``elapsed``/``now`` are computed **inside the step** (time is
    non-deterministic)."""

    def guard(step_ctx: StepContext) -> dict[str, Any]:
        started_at = _parse_iso(ctx.get("execution_started_at")) or _now()
        elapsed = (_now() - started_at).total_seconds()
        cap = DURABLE_LIMIT_DAYS * 86400.0 - elapsed - _margin_days() * 86400.0
        if needed_wait > cap or cap <= 0:
            return {
                "rollover": True,
                "capped_wait": 0.0,
                "elapsed": elapsed,
                "cap": cap,
            }
        return {
            "rollover": False,
            "capped_wait": min(needed_wait, cap),
            "elapsed": elapsed,
            "cap": cap,
        }

    return guard


def _run_rollover(context: DurableContext, ctx: dict[str, Any]) -> dict[str, Any]:
    """``rollover`` — persist ``resume_state``, increment ``execution_generation``
    to ``g+1``, set ``started_execution_generation`` (so the sweeper does not
    re-invoke), self-invoke at the qualified alias with the fresh execution
    name, and finish ``rolled_over`` (outbox-committed
    ``PlanItemStateChangeEvent(rolled_over)``)."""
    result = context.step(_make_rollover(ctx), name="rollover")
    return {"status": "rolled_over", "next_generation": result.get("next_generation")}


def _make_rollover(ctx: dict[str, Any]) -> Callable[[StepContext], dict[str, Any]]:
    def rollover(step_ctx: StepContext) -> dict[str, Any]:
        new_generation = int(ctx["execution_generation"]) + 1
        attempt = int(ctx["attempt"])
        resume_state = {
            "phase": ctx.get("phase", WAIT_FOR_COMPLETION),
            "stepId": ctx["step_id"],
            "savedAt": _now().isoformat(),
        }

        def work(conn: Any) -> None:
            before = repository.load_item(conn, str(ctx["item_id"]))
            previous = str(before["state"]) if before is not None else "running"
            repository.update_item_rollover(
                conn,
                str(ctx["item_id"]),
                resume_state=resume_state,
                execution_generation=new_generation,
                started_execution_generation=new_generation,
            )
            repository.update_item_state(conn, str(ctx["item_id"]), state="rolled_over")
            item = repository.load_item(conn, str(ctx["item_id"]))
            assert item is not None
            _write_outbox(
                conn,
                events.item_state_change_spec(item, previous_state="running"),
                correlation_id=str(ctx["correlation_id"]),
            )
            # add-entity-audit-trail: the 1-year rollover transition (the
            # actual committed prior state → rolled_over), in this same
            # transaction.
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=str(ctx["item_id"]),
                action="stateChange",
                actor=audit.system_actor(),
                correlation_id=str(ctx["correlation_id"]),
                order_id=str(ctx["product_order_id"]),
                old_values={"state": previous},
                new_values={"state": "rolled_over"},
            )

        _commit_and_publish(work)

        # Self-invoke at the qualified alias with the fresh execution name (the
        # execution role holds lambda:InvokeFunction on itself).
        arn = deps.plan_item_function_arn()
        execution_name = f"{ctx['item_id']}-g{new_generation}-a{attempt}"
        payload = json.dumps(
            {
                "planItemId": ctx["item_id"],
                "executionGeneration": new_generation,
                "attempt": attempt,
            }
        ).encode("utf-8")
        try:
            deps.get_lambda_client().invoke(
                FunctionName=arn,
                InvocationType="Event",
                DurableExecutionName=execution_name,
                Payload=payload,
            )
        except Exception as exc:  # noqa: BLE001 — the sweeper reconciles a
            # lost self-invoke (the state guard + execution name make it safe).
            logger.warning(
                "rollover self-invoke failed; absorbed (the sweeper reconciles)",
                extra={"itemId": ctx["item_id"], "failure": type(exc).__name__},
            )
        return {"next_generation": new_generation}

    return rollover
