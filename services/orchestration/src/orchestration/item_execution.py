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
import os
from collections.abc import Callable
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
from galaxy_common.scheduling import sla_basis
from galaxy_common.scheduling_config import SHIPPED_DEFAULT_LEAD_TIME_DAYS
from galaxy_common.secrets import assert_no_secrets
from orchestration import audit, deps, domain, events, plan_builder, repository

__all__ = ["handler"]

logger = logging.getLogger(__name__)

#: The durable-execution limit (the 1-year guardrail) and the rollover margin.
DURABLE_LIMIT_DAYS = 365
DEFAULT_MARGIN_DAYS = 7

#: The two wait phases a control callback can land in (the domain's constants).
WAIT_FOR_COMPLETION = domain.WAIT_FOR_COMPLETION
WAIT_FOR_OPERATOR = domain.WAIT_FOR_OPERATOR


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
    """The hub's durable completion (``{kind:"result", …}``)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["result"]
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
            # A rollover resume: the g+1 execution's load-context transitions
            # ``rolled_over → running`` (a normal start event; the coordinator
            # no-ops on it via the state guard) and continues from
            # ``resume_state`` (ADR-0020 decision 4).
            if item["state"] == "rolled_over":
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
            return {"item": item, "plan": plan}

        loaded = db.transaction(work, provider=deps.get_provider())
        if loaded is None:
            # The item (or its plan) is gone — a no-op context.
            return {"item_state": "missing"}
        item = loaded["item"]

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

        all_items = db.transaction(ponr_work, provider=deps.get_provider())
        item_views = [domain.ItemView.from_row(row) for row in all_items]
        self_view = domain.ItemView.from_row(item)
        ponr_position = domain.compute_ponr_position(item=self_view, items=item_views)

        # The compensation list: the pattern's compensation step(s) that
        # compensate this item's step (reverse order of the completed forward
        # steps — here, this step's compensation).
        compensations = _compensations_for(steps, str(item["step_id"]), step)

        completion_mode = str(step.get("completionMode", "callback"))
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
            "system": str(step.get("system", "")),
            "operation": str(step.get("operation", "")),
            "completion_mode": completion_mode,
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

        db.transaction(work, provider=deps.get_provider())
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
    return _invoke_and_wait(context, ctx, attempt=new_attempt, reentry=next_reentry)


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

        db.transaction(work, provider=deps.get_provider())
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
            events.write_outbox(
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

        return db.transaction(work, provider=deps.get_provider())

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


def _completion_sla_basis(
    conn: Any, item: dict[str, Any]
) -> tuple[datetime | None, str | None]:
    """The SLA basis date and source for a completion (add-four-date-model,
    task 3.8 / design › Workflows, complete-item): the stored basis when
    present, else recomputed with the shared rules (ADR-0035) from the item's
    committed date or the plan snapshot's acceptance date plus the snapshot's
    lead time. A legacy plan without a lead-time snapshot resolves to the
    shipped platform default (the plan-item execution role holds no SSM grant;
    the sweeper reconciliation backfills the snapshot from the live
    configuration). ``(None, None)`` when neither is known."""
    stored_date = _parse_iso(item.get("sla_basis_date"))
    if stored_date is not None:
        source = item.get("sla_basis_source")
        return stored_date, str(source) if source is not None else None
    plan = repository.load_plan(conn, str(item["plan_id"]))
    acceptance_date = (
        _parse_iso(plan.get("acceptance_date")) if plan is not None else None
    )
    if plan is not None and plan.get("lead_time_days") is not None:
        lead_time_days = int(plan["lead_time_days"])
    else:
        lead_time_days = SHIPPED_DEFAULT_LEAD_TIME_DAYS
    basis = sla_basis(
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        committed_date=_parse_iso(item.get("committed_date")),
    )
    return basis.basis_date, (basis.source.value if basis.source is not None else None)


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
            basis_date, basis_source = _completion_sla_basis(conn, before)
            requested = _parse_iso(before.get("requested_date")) or _parse_iso(
                before.get("due_date")
            )
            # The four dates: actual_date = now, forecast_date = actual_date;
            # requested/committed keep their stored values and the SLA basis is
            # recomputed only when it was null.
            repository.update_item_four_dates(
                conn,
                item_id,
                requested_date=requested,
                committed_date=_parse_iso(before.get("committed_date")),
                forecast_date=now,
                actual_date=now,
                sla_basis_date=basis_date,
                sla_basis_source=basis_source,
            )
            repository.update_item_derived_status(
                conn,
                item_id,
                at_risk=False,
                overdue=False,
                derived_status="complete",
            )
            was_at_risk = bool(before.get("at_risk") or False)
            was_in_jeopardy = bool(before.get("jeopardy") or False)
            # ADR-0038: completion excludes every jeopardy source; clear the
            # four persisted sources and the effective flag.
            repository.update_item_jeopardy_sources(
                conn,
                item_id,
                step_timer_jeopardy=False,
                slippage_jeopardy=False,
                hold_jeopardy=False,
                fallout_jeopardy=False,
                jeopardy_reason=None,
            )
            if was_in_jeopardy:
                repository.set_item_jeopardy(
                    conn, item_id, jeopardy=False, raised_at=None
                )
            item = repository.load_item(conn, item_id)
            assert item is not None

            events.write_outbox(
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
                events.write_outbox(conn, spec, correlation_id=correlation_id)
            # add-four-date-model: completion always changes the actual and
            # forecast dates (forecast_date = actual_date), so one
            # PlanItemDateChangeEvent carries the post-change dates.
            events.write_outbox(
                conn,
                events.item_date_change_spec(item),
                correlation_id=correlation_id,
            )
            if was_at_risk:
                events.write_outbox(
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
            if was_in_jeopardy:
                reason = (
                    "completed-within-due-date"
                    if basis_date is None or now <= basis_date
                    else "completed"
                )
                events.write_outbox(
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

        return db.transaction(work, provider=deps.get_provider())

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
            events.write_outbox(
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

        db.transaction(work, provider=deps.get_provider())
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
            events.write_outbox(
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

        db.transaction(work, provider=deps.get_provider())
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

        db.transaction(work, provider=deps.get_provider())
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

        db.transaction(work, provider=deps.get_provider())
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
            events.write_outbox(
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

        db.transaction(work, provider=deps.get_provider())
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

        persisted = db.transaction(load_refs, provider=deps.get_provider())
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
            events.write_outbox(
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

        db.transaction(work, provider=deps.get_provider())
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
            events.write_outbox(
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

        db.transaction(work, provider=deps.get_provider())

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
