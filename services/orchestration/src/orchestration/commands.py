"""The six command handlers, shared by the router and the coordinator.

``POST /planBuildingTrigger`` (thin wrapper over the shared plan-building
module), amendment and cancellation (PONR-aware; control callbacks via
``lambda:SendDurableExecutionCallbackSuccess`` on the item's ``callback_id``
— the coordinator's pre-send state check is an **optimization**, the
execution re-validates on receipt, TM-ORCH-02), hold/unhold and the fallout
actions (``retry``/``skip``/``compensate``/``cancel``). All commands through
the shared ``IdempotencyGateway`` (``Idempotency-Key`` required — a
resubmission returns the original result); all state changes in one
OCC-retried transaction with their outbox rows.

**The core functions are the shared domain service** (design › Handlers:
"the router and the coordinator share the same command handlers — one domain
service, one result"): the coordinator's async branches (tasks 6.3/6.4) call
the same ``apply_amendment`` / ``apply_cancellation`` / plan-build module, so
a sync and an async entry for the same revision/cancellation return the same
result and the plan is never diffed twice.

**Rejected commands publish nothing** (D12): every rejection path (400/403/
404/409) raises before any outbox row is written; the amendment rejection
stores its auditable report in ``orchestration_plan_revision`` (an audit
write, not a publication).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

import psycopg.errors
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from galaxy_common import (
    IdempotencySpec,
    OutboxRow,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    scheduling_config,
    tmf_handler,
)
from galaxy_common.audit import ActorType
from galaxy_common.auth import Caller, current_caller
from galaxy_common.db import Executor
from galaxy_common.observability import get_correlation, new_correlation_id
from galaxy_common.policy import authorize
from galaxy_common.scheduling import (
    CLASSIFIED_FINAL_PLAN_ITEM_STATES,
    ItemFacts,
    PlanItemFacts,
    derive_plan_item,
    plan_item_forecasts,
)
from galaxy_fulfillment_dsl.expand import InvalidSampleError, Sample, expand
from orchestration import (
    audit,
    config,
    deps,
    domain,
    events,
    plan_builder,
    reads,
    repository,
)
from orchestration.hub_client import ResolutionOutcome

__all__ = [
    "act_on_fallout_task_handler",
    "apply_amendment",
    "apply_cancellation",
    "apply_fallout_action",
    "apply_hold",
    "apply_unhold",
    "hold_process_flow_handler",
    "submit_amendment_handler",
    "submit_cancellation_handler",
    "trigger_plan_building",
    "trigger_plan_building_handler",
    "unhold_process_flow_handler",
]

logger = logging.getLogger(__name__)

#: The Cedar command action gating every command (D14, m-1129).
_COMMAND_ACTION = "orchestrationCommand"

#: The plan states that accept an amendment (a running plan; a held plan is
#: unheld first — the same stance the cancellation plan pins).
_AMENDABLE_STATES = frozenset({"active"})

#: The plan states that accept a cancellation (``plan_cancellation`` pins
#: ``active → cancelling → cancelled``; ``cancelling`` re-enters idempotently).
_CANCELLABLE_STATES = frozenset({"active", "cancelling"})


# --------------------------------------------------------------------------
# Closed command payloads (contract › additionalProperties: false — TM-ORCH-08)
# --------------------------------------------------------------------------


class PlanBuildingTriggerPayload(BaseModel):
    """``POST /planBuildingTrigger`` body (closed)."""

    model_config = ConfigDict(extra="forbid")

    serviceOrderId: str = Field(min_length=1, max_length=128)


class AmendmentPayload(BaseModel):
    """``POST /processFlow/{id}/amendment`` body (closed)."""

    model_config = ConfigDict(extra="forbid")

    revisionRef: str = Field(min_length=1, max_length=128)


class CancellationPayload(BaseModel):
    """``POST /processFlow/{id}/cancellation`` body (closed)."""

    model_config = ConfigDict(extra="forbid")

    cancellationRef: str = Field(min_length=1, max_length=128)


class FalloutActionPayload(BaseModel):
    """``POST /falloutTask/{id}/actions`` body (closed)."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["retry", "skip", "compensate", "cancel"]
    comment: str | None = Field(default=None, max_length=500)


def _validate_body(request: TmfRequest, model: type[BaseModel]) -> BaseModel:
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    try:
        return model.model_validate(request.json)
    except ValidationError as exc:
        errors = exc.errors()
        if errors:
            first = errors[0]
            loc = ".".join(str(part) for part in first.get("loc", ())) or "body"
            error_type = str(first.get("type", ""))
            if error_type == "extra_forbidden":
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=f"Unknown field '{loc}' is not allowed",
                ) from exc
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Invalid value for '{loc}': {first.get('msg', 'invalid value')}",
            ) from exc
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc


def _authorize_command(resource: str, resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per command (D14): ``orchestrationCommand``
    — customerProjectManager holds neither action; VP unavailable → 503, never
    access."""
    authorize(
        action=_COMMAND_ACTION,
        resource=resource,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else new_correlation_id()


def _publish_outbox_rows(rows: list[OutboxRow]) -> None:
    """Post-commit publication with absorbed failure (the outbox sweeper
    republishes anything unpublished — D12). A rejected command never reaches
    here: its transaction wrote no outbox row."""
    events.publish_rows(rows, provider=deps.get_provider())


# --------------------------------------------------------------------------
# Jeopardy sources and derived status inside command transactions
# (add-four-date-model, task 3.7 / ADR-0043)
# --------------------------------------------------------------------------


def _now() -> datetime:
    """The clock seam for the command transactions (tests may freeze it)."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class _ItemEvaluation:
    """The evaluated jeopardy sources and derived values of one plan item."""

    step_timer_jeopardy: bool
    slippage_jeopardy: bool
    hold_jeopardy: bool
    fallout_jeopardy: bool
    effective_jeopardy: bool
    at_risk: bool
    overdue: bool
    derived_status: str | None


def _parse_datetime(value: Any) -> datetime | None:
    """Parse a stored date column (isoformat string or datetime) to a tz-aware
    UTC instant; ``None`` / unparseable → ``None``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return (
            value.astimezone(UTC)
            if value.tzinfo is not None
            else value.replace(tzinfo=UTC)
        )
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (
        parsed.astimezone(UTC)
        if parsed.tzinfo is not None
        else parsed.replace(tzinfo=UTC)
    )


def _evaluate_item(
    *,
    item: dict[str, Any],
    plan_state: str,
    acceptance_date: datetime | None,
    lead_time_days: int,
    now: datetime,
    at_risk_window_days: int,
) -> _ItemEvaluation:
    """Evaluate one plan item's jeopardy sources and derived values with the
    shared derivation rules (ADR-0040 / ADR-0043): ``stepTimer`` (persisted,
    cleared by Overdue/final), ``slippage`` (``forecast > basis`` while not
    Overdue and not final), ``hold`` (plan state ``hold``, item not final) and
    ``fallout`` (state ``fallout``); final/completed states exclude all
    sources. The effective flag is their OR."""
    state = str(item.get("state") or "")
    final = state in CLASSIFIED_FINAL_PLAN_ITEM_STATES
    derived = derive_plan_item(
        facts=PlanItemFacts(
            state=state,
            acceptance_date=acceptance_date,
            lead_time_days=lead_time_days,
            committed_date=_parse_datetime(item.get("committed_date")),
            forecast_date=_parse_datetime(item.get("forecast_date")),
            actual_date=_parse_datetime(item.get("actual_date")),
        ),
        now=now,
        at_risk_window_days=at_risk_window_days,
    )
    overdue = derived.overdue
    slippage = (
        not final
        and not overdue
        and derived.effective_forecast_date is not None
        and derived.sla_basis_date is not None
        and derived.effective_forecast_date > derived.sla_basis_date
    )
    step_timer = (
        bool(item.get("step_timer_jeopardy") or False) and not final and not overdue
    )
    hold = plan_state == "hold" and not final
    fallout = state == "fallout" and not final
    return _ItemEvaluation(
        step_timer_jeopardy=step_timer,
        slippage_jeopardy=slippage,
        hold_jeopardy=hold,
        fallout_jeopardy=fallout,
        effective_jeopardy=step_timer or slippage or hold or fallout,
        at_risk=derived.at_risk,
        overdue=derived.overdue,
        derived_status=(
            derived.derived_status.value if derived.derived_status is not None else None
        ),
    )


def _raise_reason(
    item: dict[str, Any], evaluation: _ItemEvaluation, *, default: str
) -> str:
    """The reason naming the source that flipped the effective flag to true."""
    if evaluation.hold_jeopardy and not bool(item.get("hold_jeopardy") or False):
        return "order-held"
    if evaluation.fallout_jeopardy and not bool(item.get("fallout_jeopardy") or False):
        return "fallout"
    if evaluation.slippage_jeopardy and not bool(
        item.get("slippage_jeopardy") or False
    ):
        return "forecast-slippage"
    if evaluation.step_timer_jeopardy and not bool(
        item.get("step_timer_jeopardy") or False
    ):
        return "sweeper-threshold"
    return default


def _apply_jeopardy_evaluation(
    conn: Executor,
    *,
    item: dict[str, Any],
    evaluation: _ItemEvaluation,
    actor: tuple[str, ActorType],
    correlation_id: str,
    now: datetime,
    raise_reason: str,
    clear_reason: str,
    outbox_rows: list[OutboxRow],
) -> None:
    """Diff the evaluated sources against the stored row and write only the
    changed values: the four source flags + reason via
    :func:`repository.update_item_jeopardy_sources`, and the effective flag
    via :func:`repository.set_item_jeopardy` only on a flip — a raise or clear
    publishes exactly one ``PlanJeopardy*`` event and one audit entry
    (ADR-0043: at most one per transition)."""
    item_id = str(item["id"])
    previous_effective = bool(item.get("jeopardy") or False)
    previous_reason = item.get("jeopardy_reason")
    previous_sources = (
        bool(item.get("step_timer_jeopardy") or False),
        bool(item.get("slippage_jeopardy") or False),
        bool(item.get("hold_jeopardy") or False),
        bool(item.get("fallout_jeopardy") or False),
    )
    new_sources = (
        evaluation.step_timer_jeopardy,
        evaluation.slippage_jeopardy,
        evaluation.hold_jeopardy,
        evaluation.fallout_jeopardy,
    )
    effective_changed = evaluation.effective_jeopardy != previous_effective
    if effective_changed and evaluation.effective_jeopardy:
        new_reason: str | None = _raise_reason(item, evaluation, default=raise_reason)
    elif effective_changed:
        new_reason = None
    else:
        new_reason = previous_reason
    if new_sources != previous_sources or new_reason != previous_reason:
        repository.update_item_jeopardy_sources(
            conn,
            item_id,
            step_timer_jeopardy=evaluation.step_timer_jeopardy,
            slippage_jeopardy=evaluation.slippage_jeopardy,
            hold_jeopardy=evaluation.hold_jeopardy,
            fallout_jeopardy=evaluation.fallout_jeopardy,
            jeopardy_reason=new_reason,
        )
    if not effective_changed:
        return
    if evaluation.effective_jeopardy:
        assert new_reason is not None
        repository.set_item_jeopardy(conn, item_id, jeopardy=True, raised_at=now)
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.jeopardy_raised_spec(item, reason=new_reason),
                correlation_id=correlation_id,
            )
        )
        audit.write(
            conn,
            entity_type="planItem",
            entity_id=item_id,
            action="jeopardyRaised",
            actor=actor,
            correlation_id=correlation_id,
            order_id=str(item["product_order_id"]),
            old_values={"jeopardy": False},
            new_values={"jeopardy": True},
            context={"reason": new_reason},
        )
    else:
        repository.set_item_jeopardy(conn, item_id, jeopardy=False, raised_at=None)
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.jeopardy_cleared_spec(item, reason=clear_reason),
                correlation_id=correlation_id,
            )
        )
        audit.write(
            conn,
            entity_type="planItem",
            entity_id=item_id,
            action="jeopardyCleared",
            actor=actor,
            correlation_id=correlation_id,
            order_id=str(item["product_order_id"]),
            old_values={"jeopardy": True},
            new_values={"jeopardy": False},
            context={"reason": clear_reason},
        )


def _plan_context(
    plan: dict[str, Any] | None,
) -> tuple[datetime | None, int]:
    """The plan snapshot evaluation inputs: the acceptance instant and the
    lead time (the snapshot's value, else the shipped/configured default for a
    legacy row without a snapshot)."""
    defaults = scheduling_config.get_scheduling_defaults()
    acceptance_date = (
        _parse_datetime(plan.get("acceptance_date")) if plan is not None else None
    )
    lead_time_days = defaults.default_lead_time_days
    if plan is not None and plan.get("lead_time_days") is not None:
        lead_time_days = int(plan["lead_time_days"])
    return acceptance_date, lead_time_days


def _evaluate_plan_items(
    conn: Executor,
    *,
    plan: dict[str, Any] | None,
    items: list[dict[str, Any]],
    plan_state: str,
    actor: tuple[str, ActorType],
    correlation_id: str,
    now: datetime,
    raise_reason: str,
    clear_reason: str,
    outbox_rows: list[OutboxRow],
) -> None:
    """Evaluate every given item's jeopardy sources with the new plan state
    and write the diffs + transition events inside the caller's transaction."""
    defaults = scheduling_config.get_scheduling_defaults()
    acceptance_date, lead_time_days = _plan_context(plan)
    for item in items:
        evaluation = _evaluate_item(
            item=item,
            plan_state=plan_state,
            acceptance_date=acceptance_date,
            lead_time_days=lead_time_days,
            now=now,
            at_risk_window_days=defaults.at_risk_window_days,
        )
        _apply_jeopardy_evaluation(
            conn,
            item=item,
            evaluation=evaluation,
            actor=actor,
            correlation_id=correlation_id,
            now=now,
            raise_reason=raise_reason,
            clear_reason=clear_reason,
            outbox_rows=outbox_rows,
        )


def _apply_cancellation_effects(
    conn: Executor,
    *,
    plan: dict[str, Any],
    item: dict[str, Any],
    actor: tuple[str, ActorType],
    correlation_id: str,
    now: datetime,
    outbox_rows: list[OutboxRow],
) -> None:
    """The cancellation evaluation for one item cancelled in-transaction
    (add-four-date-model, task 3.7): the shared derivation yields derived
    status ``notApplicable`` with At-Risk and Overdue false; the derived
    columns are set, an At-Risk flip publishes exactly one
    ``PlanItemAtRiskClearedEvent`` (reason ``not-applicable``) and all
    jeopardy sources clear (an effective flip publishes one cleared event)."""
    item_id = str(item["id"])
    defaults = scheduling_config.get_scheduling_defaults()
    acceptance_date, lead_time_days = _plan_context(plan)
    evaluation = _evaluate_item(
        item=item,
        plan_state=str(plan.get("state") or "active"),
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        now=now,
        at_risk_window_days=defaults.at_risk_window_days,
    )
    updated_item = {
        **item,
        "derived_status": evaluation.derived_status,
        "at_risk": evaluation.at_risk,
        "overdue": evaluation.overdue,
    }
    stored_at_risk = bool(item.get("at_risk") or False)
    if (
        stored_at_risk
        or bool(item.get("overdue") or False)
        or item.get("derived_status") != evaluation.derived_status
    ):
        repository.update_item_derived_status(
            conn,
            item_id,
            at_risk=evaluation.at_risk,
            overdue=evaluation.overdue,
            derived_status=evaluation.derived_status,
        )
    if stored_at_risk:
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.item_at_risk_cleared_spec(updated_item, reason="not-applicable"),
                correlation_id=correlation_id,
            )
        )
    _apply_jeopardy_evaluation(
        conn,
        item=updated_item,
        evaluation=evaluation,
        actor=actor,
        correlation_id=correlation_id,
        now=now,
        raise_reason="fallout",
        clear_reason="recovered",
        outbox_rows=outbox_rows,
    )


# --------------------------------------------------------------------------
# Revision-added plan-item date seeding (add-four-date-model, CR-2)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _AddedItemDates:
    """The four-date / SLA-basis / derived-status seed for one revision-added
    plan item, computed like the plan builder from the order's dates and the
    plan snapshot (CR-2)."""

    requested_date: datetime | None
    committed_date: datetime | None
    forecast_date: datetime | None
    sla_basis_date: datetime | None
    sla_basis_source: str | None
    at_risk: bool
    overdue: bool
    derived_status: str | None


def _product_order_item_id(soi: dict[str, Any]) -> str | None:
    """The service order item's ``productOrderItemId`` — the join key to the
    product order item the plan item belongs to (the plan builder's rule)."""
    raw = soi.get("productOrderItemId")
    if raw is None:
        return None
    text = str(raw)
    return text or None


def _item_product_key(item: dict[str, Any]) -> str:
    """The product key the forecast graph groups a stored plan item under —
    the product order item id when known, else a per-service-order-item key
    (the plan builder's and the coordinator's key)."""
    product_order_item_id = item.get("product_order_item_id")
    if product_order_item_id:
        return str(product_order_item_id)
    return f"service-order-item:{item.get('service_order_item_id')}"


def _plan_product_prerequisites(plan: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """The plan snapshot's product dependency edges as the ``products``
    mapping ``plan_item_forecasts`` consumes (product key → prerequisite
    keys)."""
    products: dict[str, list[str]] = {}
    for edge in plan.get("product_dependencies") or []:
        if not isinstance(edge, dict):
            continue
        item_id = edge.get("itemId")
        depends_on = edge.get("dependsOnItemId")
        if isinstance(item_id, str) and isinstance(depends_on, str):
            products.setdefault(item_id, []).append(depends_on)
    return {key: tuple(values) for key, values in products.items()}


def _stored_plan_order_dates(
    items: list[dict[str, Any]],
) -> tuple[datetime | None, datetime | None]:
    """The plan's stored view of the order's requested/committed dates — the
    fallback when the product order cannot be read (each item carries the
    order's dates; the first non-null value wins)."""
    requested: datetime | None = None
    committed: datetime | None = None
    for item in items:
        if requested is None:
            requested = _parse_datetime(item.get("requested_date"))
            if requested is None:
                requested = _parse_datetime(item.get("due_date"))
        if committed is None:
            committed = _parse_datetime(item.get("committed_date"))
    return requested, committed


def _initial_at_risk_raise_reason(
    item: dict[str, Any], *, at_risk_window_days: int
) -> str:
    """The reason a revision-added item enters At-Risk at insertion: the
    forecast strictly past the SLA basis (``forecast-past-basis``), else —
    reachable only when the at-risk window is positive — within the window
    before it (``forecast-within-window``, mirroring the plan builder's
    build-time raise, CR-3)."""
    forecast = _parse_datetime(item.get("forecast_date"))
    basis = _parse_datetime(item.get("sla_basis_date"))
    if forecast is not None and basis is not None and forecast > basis:
        return "forecast-past-basis"
    if at_risk_window_days > 0:
        return "forecast-within-window"
    return "forecast-past-basis"


def _added_item_dates(
    *,
    plan: dict[str, Any],
    existing_items: list[dict[str, Any]],
    additions: list[tuple[dict[str, Any], list[Any], dict[str, str | None], Any]],
    requested_date: datetime | None,
    committed_date: datetime | None,
    now: datetime,
    at_risk_window_days: int,
) -> dict[str, _AddedItemDates]:
    """Compute the seed for every revision-added item exactly as the plan
    builder does (CR-2): the forecast graph spans the plan's existing items
    plus the added ones (plan snapshot acceptance/lead time and product
    edges, item dependency edges), then the SLA basis, At-Risk/Overdue and
    derived status come from ``galaxy_common.scheduling`` with the live
    at-risk window. Keys are the plan builder's ``<soi id>:<expander item
    id>`` temporary keys."""
    acceptance_date, lead_time_days = _plan_context(plan)
    products = _plan_product_prerequisites(plan)
    dependencies: dict[str, list[str]] = {}
    item_facts: list[ItemFacts] = []
    for item in existing_items:
        item_id = str(item["id"])
        dependencies[item_id] = [
            str(dependency) for dependency in (item.get("depends_on") or [])
        ]
        item_facts.append(
            ItemFacts(
                key=item_id,
                product_key=_item_product_key(item),
                state=str(item.get("state") or ""),
                forecast_date=_parse_datetime(item.get("forecast_date")),
                actual_date=_parse_datetime(item.get("actual_date")),
            )
        )
    added_keys: list[str] = []
    for soi, preview_items, _step_names, _resolved in additions:
        soi_key = str(soi["id"])
        product_key = _product_order_item_id(soi) or f"service-order-item:{soi_key}"
        for plan_item in preview_items:
            temp_key = f"{soi_key}:{plan_item.item_id}"
            dependencies[temp_key] = [
                f"{soi_key}:{dependency}" for dependency in plan_item.depends_on
            ]
            item_facts.append(
                ItemFacts(
                    key=temp_key,
                    product_key=product_key,
                    state="pending",
                    forecast_date=None,
                    actual_date=None,
                )
            )
            added_keys.append(temp_key)
    forecasts = plan_item_forecasts(
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        dependencies=dependencies,
        products=products,
        items=item_facts,
    )
    seeds: dict[str, _AddedItemDates] = {}
    for temp_key in added_keys:
        forecast_date = forecasts.get(temp_key)
        derived = derive_plan_item(
            facts=PlanItemFacts(
                state="pending",
                acceptance_date=acceptance_date,
                lead_time_days=lead_time_days,
                committed_date=committed_date,
                forecast_date=forecast_date,
                actual_date=None,
            ),
            now=now,
            at_risk_window_days=at_risk_window_days,
        )
        seeds[temp_key] = _AddedItemDates(
            requested_date=requested_date,
            committed_date=committed_date,
            forecast_date=derived.effective_forecast_date,
            sla_basis_date=derived.sla_basis_date,
            sla_basis_source=(
                derived.sla_basis_source.value
                if derived.sla_basis_source is not None
                else None
            ),
            at_risk=derived.at_risk,
            overdue=derived.overdue,
            derived_status=(
                derived.derived_status.value
                if derived.derived_status is not None
                else None
            ),
        )
    return seeds


# --------------------------------------------------------------------------
# Control callbacks and re-invoke (design › D7 / TM-ORCH-02)
# --------------------------------------------------------------------------


def _send_control_callback(item_id: str, command: str) -> bool:
    """Send a ``{kind: "control", command}`` callback on the item's active
    ``callback_id`` via ``lambda:SendDurableExecutionCallbackSuccess``.

    The **pre-send state check is an optimization, not the guarantee**
    (TM-ORCH-02): between this send and the callback landing, the item can
    complete and cross PONR — the execution re-validates every control
    command against its own phase and PONR position on receipt (the 3.2 rule
    table) and rejects with a no-op + audit. Returns ``False`` when the item
    carries no active callback id (the execution ended) or the delivery
    failed (absorbed — logged; the sweeper/coordinator reconciles).
    """
    item = db.transaction(
        lambda conn: repository.load_item(conn, item_id),
        provider=deps.get_provider(),
    )
    if item is None:
        return False
    callback_id = item.get("callback_id")
    if not callback_id:
        logger.warning(
            "control callback skipped: the item carries no active callback id",
            extra={"itemId": item_id, "command": command},
        )
        return False
    payload = json.dumps({"kind": "control", "command": command}).encode("utf-8")
    try:
        deps.get_lambda_client().send_durable_execution_callback_success(
            CallbackId=str(callback_id), Result=payload
        )
    except Exception as exc:  # noqa: BLE001 — a delivery failure is absorbed
        # (CallbackTimeoutException: the callback expired/closed — the
        # execution ended; the sweeper/coordinator reconciles). The error
        # names only the exception type.
        logger.warning(
            "control callback delivery failed; absorbed",
            extra={"command": command, "failure": type(exc).__name__},
        )
        return False
    return True


def _reinvoke_item(item: dict[str, Any], attempt: int) -> None:
    """Coordinator re-invoke with the new attempt (the execution ended — a
    fresh execution name ``<planItemId>-g<gen>-a<attempt>``; the stable-tuple
    payload keeps the named-execution idempotency, design › Workflows).

    **Degrades to a logged no-op (m-1244):** the ARN resolution and the invoke
    both run inside the absorber below. The router's env does not set
    ``GALAXY_PLAN_ITEM_FUNCTION_ARN`` and its IAM grants
    ``SendDurableExecutionCallback*`` but **not** ``lambda:InvokeFunction`` on
    the plan-item alias, so a fallout retry that reaches this path (the item
    carries no active ``callback_id`` — the execution ended) would otherwise
    raise ``RuntimeError`` from :func:`deps.plan_item_function_arn` **outside**
    the absorber and surface as a contained 500. Degrading to a no-op is safe:
    the retry transaction (item → running, new attempt; task resolved; outbox)
    has **already committed** by the time this runs, and the sweeper re-invokes
    the running-unconfirmed start (D3/D6 safety net) — the retry is effectively
    applied; the operator simply gets a 200 instead of a 500 in that rare
    window. The coordinator's env **does** set the ARN, so its re-invoke is
    unaffected."""
    generation = int(item["execution_generation"])
    execution_name = f"{item['id']}-g{generation}-a{attempt}"
    payload = json.dumps(
        {
            "planItemId": item["id"],
            "executionGeneration": generation,
            "attempt": attempt,
        }
    ).encode("utf-8")
    try:
        # The ARN resolution is INSIDE the try (m-1244): a missing
        # GALAXY_PLAN_ITEM_FUNCTION_ARN (the router) raises RuntimeError here
        # and is absorbed like any other re-invoke failure.
        arn = deps.plan_item_function_arn()
        deps.get_lambda_client().invoke(
            FunctionName=arn,
            InvocationType="Event",
            DurableExecutionName=execution_name,
            Payload=payload,
        )
    except Exception as exc:  # noqa: BLE001 — DurableExecutionAlreadyStarted
        # Exception is a benign no-op (the state guard is the primary
        # defense, design D3); a missing ARN / InvokeFunction grant (the
        # router — m-1244) and any other failure are absorbed — the retry
        # transaction has committed and the sweeper re-invokes unconfirmed
        # starts, so the retry is effectively applied.
        logger.warning(
            "item re-invoke failed; absorbed (the sweeper reconciles)",
            extra={"itemId": item["id"], "failure": type(exc).__name__},
        )


# --------------------------------------------------------------------------
# Plan building (the sync entry — a thin wrapper over the shared module)
# --------------------------------------------------------------------------


def trigger_plan_building(
    service_order_id: str, *, correlation_id: str | None = None
) -> dict[str, Any]:
    """Build (or return the original of) the plan for a service order — the
    one idempotent result (D1). The ``IdempotencyGateway`` wrapping lives in
    the handler below; this function is the shared domain service the
    coordinator's async branch also calls."""
    result = plan_builder.build_plan_for_service_order(
        service_order_id,
        correlation_id=correlation_id or _correlation_id(),
    )
    return reads.plan_to_resource(result.plan)


# --------------------------------------------------------------------------
# Amendment (design › D8 / Flow 4 — shared with the coordinator's branch)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AmendmentOutcome:
    """The one amendment result: ``applied`` (the diff was committed),
    ``already-applied`` (the revision ref was already applied — a duplicate
    notification or a sync entry after the async branch; the plan is not
    diffed twice) or ``rejected`` (post-PONR with no follow-on realization —
    the TMF-shaped report names the item; **nothing is published**)."""

    plan: dict[str, Any]
    status: Literal["applied", "already-applied", "rejected"]
    rejection: dict[str, Any] | None = None


def _item_views_with_fingerprints(
    items: list[dict[str, Any]],
) -> list[domain.ItemView]:
    """The plan items as the diff engine sees them, each carrying the
    build-time input fingerprint the plan builder persisted in the dedicated
    ``input_fingerprint`` column (m-1166 — NOT the ``resume_state`` slot,
    which is rollover-owned)."""
    views: list[domain.ItemView] = []
    for item in items:
        view = domain.ItemView.from_row(item)
        fingerprint = item.get("input_fingerprint")
        if isinstance(fingerprint, str):
            view = replace(view, input_fingerprint=fingerprint)
        views.append(view)
    return views


def _service_order_item_views(
    order: dict[str, Any],
) -> list[domain.ServiceOrderItemView]:
    views: list[domain.ServiceOrderItemView] = []
    for soi in order.get("serviceOrderItem") or []:
        if not isinstance(soi, dict):
            continue
        views.append(
            domain.ServiceOrderItemView(
                id=str(soi["id"]),
                fingerprint=plan_builder.input_fingerprint(soi),
                site_id=plan_builder.site_of(soi),
            )
        )
    return views


def _rfc3339_utc(instant: datetime) -> str:
    """RFC 3339 UTC with the ``Z`` suffix (the resolution query ``instant``)."""
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def apply_amendment(
    plan_id: str,
    revision_ref: str,
    *,
    correlation_id: str | None = None,
    caller: Caller | None = None,
) -> AmendmentOutcome:
    """Run the 3.3 diff against the running plan and apply or reject it —
    the shared domain service (the router's sync command and the
    coordinator's revision branch both call it; the
    ``last_applied_revision_ref`` compare-and-set makes a duplicate
    notification change nothing).

    ``caller`` is the **verified** principal of the HTTP amendment command
    path (``POST /processFlow/{id}/amendment``); the event-driven
    ``OrderRevisionReceived`` path passes ``None`` → the component/``system``
    actor with ``context {amendmentTrigger: "event"}`` (the event envelope
    carries no actor extension — design › Workflows 3, threat-model T-5)."""
    correlation_id = correlation_id or _correlation_id()
    actor = audit.actor_for(caller)
    # The event-driven path records the component as the submitting actor and
    # marks the trigger (the human submitter is named on the originating
    # product-ordering ``revise`` entry; the correlation id links the trails).
    amendment_context: dict[str, Any] = (
        {} if caller is not None else {"amendmentTrigger": "event"}
    )

    def load(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        plan = repository.load_plan(conn, plan_id)
        if plan is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND, message=f"No processFlow with id {plan_id}."
            )
        return plan, repository.load_items_for_plan(conn, plan_id)

    plan, items = db.transaction(load, provider=deps.get_provider())
    plan_view = domain.PlanView.from_row(plan)

    if domain.revision_already_applied(plan=plan_view, revision_ref=revision_ref):
        # A duplicate revision notification / a sync entry after the async
        # branch: the original result, the plan is not diffed twice.
        return AmendmentOutcome(plan=plan, status="already-applied")

    if plan["state"] not in _AMENDABLE_STATES:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(f"A plan in state '{plan['state']}' cannot accept an amendment"),
        )

    # The current (post-revision) service order — the event is a trigger,
    # not a data source (ADR-0015).
    order = deps.get_upstream_client().get_service_order(plan["service_order_id"])
    diff = domain.diff_revision(
        service_order_items=_service_order_item_views(order),
        plan_items=_item_views_with_fingerprints(items),
    )

    rejected_entries = [
        entry
        for entry in (*diff.changed, *diff.removed)
        if entry.action == domain.DIFF_ACTION_FOLLOW_ON_OR_REJECT
    ]
    if rejected_entries:
        # Post-PONR (or terminal) with no follow-on realization: the
        # amendment is rejected with the TMF-shaped report naming the item.
        # The auditable diff + report is stored (an audit write); **nothing
        # is published**.
        report = domain.build_amendment_rejection_report(
            revision_ref=revision_ref, entries=rejected_entries
        )

        def store_rejection(conn: Any) -> None:
            try:
                repository.insert_revision(
                    conn,
                    plan_id=plan_id,
                    generation=plan["generation"],
                    revision_ref=revision_ref,
                    diff=diff.to_dict(),
                    outcome="rejected",
                    rejection_report=report,
                )
            except psycopg.errors.UniqueViolation:
                # The (plan_id, revision_ref) backstop: the rejection was
                # already recorded — the rejection is idempotent (no second
                # audit entry either).
                return
            # add-entity-audit-trail (design › D6 / Workflows 3): one
            # ``revisionRejected`` entry per post-PONR item, carrying the
            # stable reason code the 409 report carries, in this same
            # transaction as the rejection report. Every entry references the
            # plan generation and the revision's submitting actor.
            reason = str(report.get("reason", "AmendmentRejectedPastPONR"))
            for entry in rejected_entries:
                if not entry.item_id:
                    continue
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=entry.item_id,
                    action="revisionRejected",
                    actor=actor,
                    correlation_id=correlation_id,
                    order_id=str(plan["product_order_id"]),
                    context={
                        **amendment_context,
                        "generation": plan["generation"],
                        "revisionRef": revision_ref,
                        "reason": reason,
                    },
                )

        db.transaction(store_rejection, provider=deps.get_provider())
        return AmendmentOutcome(plan=plan, status="rejected", rejection=report)

    # Resolve + expand the added items BEFORE the transaction (network I/O).
    # add-four-date-model (CR-2): the revision-added items are seeded with the
    # order's requested/committed dates exactly like the plan builder — the
    # current product order is the source of truth (ADR-0015), read once
    # outside the transaction. When that read is unavailable the plan's
    # stored order dates are the fallback (the sweeper's reconciliation pass
    # repairs any drift within one sweep interval). An amendment without
    # added items needs no order read.
    requested_date: datetime | None = None
    committed_date: datetime | None = None
    product_order: dict[str, Any] | None = None
    if diff.added:
        try:
            product_order = deps.get_product_ordering_client().get_product_order(
                str(plan["product_order_id"])
            )
        except Exception as exc:  # noqa: BLE001 — fallback to the plan's stored dates
            logger.warning(
                "amendment product-order read failed; seeding added items from "
                "the plan's stored order dates",
                extra={"planId": plan_id, "failure": type(exc).__name__},
            )
            requested_date, committed_date = _stored_plan_order_dates(items)
        else:
            requested_date = _parse_datetime(
                product_order.get("requestedCompletionDate")
            )
            committed_date = _parse_datetime(
                product_order.get("expectedCompletionDate")
            )

    additions: list[tuple[dict[str, Any], list[Any], dict[str, str | None], Any]] = []
    soi_by_id = {
        str(soi["id"]): soi
        for soi in order.get("serviceOrderItem") or []
        if isinstance(soi, dict)
    }
    for entry in diff.added:
        soi = soi_by_id.get(entry.service_order_item_id)
        if soi is None:
            continue
        service = soi.get("service") or {}
        specification = service.get("serviceSpecification") or {}
        spec_id = specification.get("id")
        if not spec_id:
            continue
        resolved = deps.get_catalog_client().resolve_published_pattern(str(spec_id))
        sites = plan_builder.sites_of(soi)
        try:
            preview = expand(resolved.document, Sample.of(sites))
        except InvalidSampleError as exc:
            raise TmfApiError(
                TmfErrorKind.VALIDATION, reason="InvalidSample", message=str(exc)
            ) from exc
        step_names: dict[str, str | None] = {}
        for step in resolved.document.get("steps") or []:
            if isinstance(step, dict) and step.get("id"):
                name = step.get("name")
                step_names[str(step["id"])] = str(name) if name else None
        # bind-plan-items-to-their-site (design §1 call site 2, ADR-0053 D1):
        # the added items record their site by the same rule as the plan
        # builder. `expand()` above ran `validate_sample` on `sites_of(soi)`,
        # so the bound site is a validated sample site (threat-model ADV-2);
        # existing items are not in `additions` and keep their recorded site.
        additions.append(
            (
                soi,
                [plan_builder.bind_item_site(item, soi) for item in preview.items],
                step_names,
                resolved,
            )
        )

    amendment_now = _now()

    # Amendment-add capability resolution (design §5.2, D4/ADR-0038): resolve
    # ONLY the items added by this revision, after expanding and before the
    # revision transaction. Existing, amended-in-place, removed and past-PONR
    # items keep their pinned routing and are never re-resolved. The
    # product order read above is reused; one amendment instant, one hub call per distinct (capability, context); an
    # unregistered capability (400 UnknownCapability) or a hub outage (503
    # DependencyUnavailable) stops here, leaving no added items, no revision
    # row and no outbox row.
    has_capability_step = any(
        "capability" in plan_item.attributes
        for _soi, preview_items, _step_names, _resolved in additions
        for plan_item in preview_items
    )
    pinned_by_item: dict[tuple[int, str], dict[str, Any]] = {}
    if has_capability_step:
        if product_order is None:
            # The best-effort date read above failed. Dates can fall back to
            # the stored plan; the resolution context cannot, so read again
            # and let a failure stop the amendment.
            product_order = deps.get_product_ordering_client().get_product_order(
                str(plan["product_order_id"])
            )
        instant_text = _rfc3339_utc(amendment_now)
        hub = deps.get_hub_client()
        cache: dict[tuple[str, str], ResolutionOutcome] = {}
        for addition_index, (soi, preview_items, _step_names, _resolved) in enumerate(
            additions
        ):
            context = plan_builder.order_context(order, product_order, soi)
            for plan_item in preview_items:
                if "capability" not in plan_item.attributes:
                    continue
                capability = str(plan_item.attributes["capability"])
                outcome = plan_builder.resolve_capability_outcome(
                    hub,
                    capability=capability,
                    context=context,
                    instant=instant_text,
                    cache=cache,
                )
                pinned_by_item[(addition_index, plan_item.item_id)] = (
                    plan_builder.pinned_routing(
                        outcome, capability, resolved_at=amendment_now
                    )
                )

    # add-four-date-model (CR-2): the four dates, SLA basis and derived status
    # for every added item, computed with the shared derivation rules exactly
    # like the plan builder (forecast from the plan snapshot and the whole
    # item/product dependency graph, the live at-risk window, the order's
    # dates). Pure computation BEFORE the transaction.
    at_risk_window_days = (
        scheduling_config.get_scheduling_defaults().at_risk_window_days
    )
    added_item_dates = (
        _added_item_dates(
            plan=plan,
            existing_items=items,
            additions=additions,
            requested_date=requested_date,
            committed_date=committed_date,
            now=amendment_now,
            at_risk_window_days=at_risk_window_days,
        )
        if additions
        else {}
    )

    # add-entity-audit-trail (m-1555 item 3): the per-field old/new pairs for
    # the ``revisionAmended`` entries — each pre-PONR changed item's STORED
    # build inputs (``input_values``) vs the post-revision service-order-item
    # inputs. Computed BEFORE the transaction (pure). A pre-existing NULL-
    # inputs item yields ``({}, {}, False)`` → ``context {oldValuesRecorded:
    # false}`` (no back-fill; no fabricated field changes).
    items_by_id = {str(item["id"]): item for item in items}
    amended_diffs: dict[str, tuple[dict[str, Any], dict[str, Any], bool]] = {}
    for entry in diff.changed:
        if entry.action != domain.DIFF_ACTION_AMEND or not entry.item_id:
            continue
        plan_item = items_by_id.get(entry.item_id)
        stored = plan_item.get("input_values") if plan_item is not None else None
        soi = soi_by_id.get(entry.service_order_item_id)
        new_inputs = plan_builder.input_values(soi) if soi is not None else {}
        changes = domain.diff_build_inputs(stored, new_inputs)
        amended_diffs[entry.item_id] = (
            {field: old for field, (old, _new) in changes.items()},
            {field: new for field, (_old, new) in changes.items()},
            stored is not None,
        )

    def work(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]] | None:
        applied = repository.compare_and_set_revision_ref(
            conn, plan_id, revision_ref=revision_ref
        )
        if not applied:
            # A concurrent winner applied the ref first — the loser reloads
            # and returns the original result (the plan is not diffed twice).
            return None
        generation = domain.next_revision_generation(plan=plan_view)
        if not repository.increment_plan_generation(
            conn, plan_id, generation=generation
        ):
            # A concurrent amendment changed the generation: raise a
            # retryable serialization conflict so the whole transaction
            # retries (galaxy-dsql OCC rule).
            raise psycopg.errors.SerializationFailure(
                "concurrent plan generation change"
            )
        repository.insert_revision(
            conn,
            plan_id=plan_id,
            generation=generation,
            revision_ref=revision_ref,
            diff=diff.to_dict(),
            outcome="applied",
            rejection_report=None,
        )
        added_rows: list[tuple[str, str]] = []
        added_row_ids: list[str] = []
        for addition_index, (soi, preview_items, step_names, resolved) in enumerate(
            additions
        ):
            fingerprint = plan_builder.input_fingerprint(soi)
            values = plan_builder.input_values(soi)
            soi_key = str(soi["id"])
            product_order_item_id = _product_order_item_id(soi)
            id_map: dict[str, str] = {}
            for plan_item in preview_items:
                # Fixed-system / non-capability items pass no pinned columns
                # (the nullable columns read NULL); capability items pass the
                # pinned routing resolved above.
                pinned = pinned_by_item.get((addition_index, plan_item.item_id)) or {}
                seed = added_item_dates[f"{soi_key}:{plan_item.item_id}"]
                row_id = repository.insert_item(
                    conn,
                    plan_id=plan_id,
                    service_order_id=plan["service_order_id"],
                    product_order_id=plan["product_order_id"],
                    service_order_item_id=soi_key,
                    pattern_id=resolved.pattern_id,
                    pattern_version=resolved.version,
                    step_id=plan_item.step_id,
                    step_name=step_names.get(plan_item.step_id),
                    site_id=plan_item.site_id,
                    depends_on=[id_map[dep] for dep in plan_item.depends_on],
                    ponr=plan_item.ponr,
                    # due_date is retained as the requested-date alias, written
                    # in lockstep with requested_date (design › D1).
                    due_date=seed.requested_date,
                    requested_date=seed.requested_date,
                    committed_date=seed.committed_date,
                    forecast_date=seed.forecast_date,
                    actual_date=None,
                    sla_basis_date=seed.sla_basis_date,
                    sla_basis_source=seed.sla_basis_source,
                    at_risk=seed.at_risk,
                    overdue=seed.overdue,
                    derived_status=seed.derived_status,
                    input_fingerprint=fingerprint,
                    input_values=values,
                    product_order_item_id=product_order_item_id,
                    **pinned,
                )
                id_map[plan_item.item_id] = row_id
                added_row_ids.append(row_id)
                added_rows.append((row_id, str(plan["product_order_id"])))
        # add-entity-audit-trail (design › D6 / Workflows 3): one
        # classification entry per plan item for this revision —
        # ``revisionAmended`` (per-field old/new from the stored inputs),
        # ``revisionCancelled`` (removed pre-PONR), ``revisionUntouched`` (the
        # diff leaves alone — no fabricated field changes) and
        # ``revisionAdded`` (the expand-and-add rows). Every entry references
        # the new plan generation and the revision's submitting actor, in this
        # same OCC transaction that increments the generation and stores the
        # revision report.
        base_context: dict[str, Any] = {
            **amendment_context,
            "generation": generation,
            "revisionRef": revision_ref,
        }
        changed_item_ids = {entry.item_id for entry in diff.changed if entry.item_id}
        removed_item_ids = {entry.item_id for entry in diff.removed if entry.item_id}
        for item in items:
            item_id = str(item["id"])
            order_id = str(item["product_order_id"])
            if item_id in changed_item_ids:
                old_map, new_map, recorded = amended_diffs.get(item_id, ({}, {}, False))
                context = dict(base_context)
                if not recorded:
                    context["oldValuesRecorded"] = False
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=item_id,
                    action="revisionAmended",
                    actor=actor,
                    correlation_id=correlation_id,
                    order_id=order_id,
                    old_values=old_map,
                    new_values=new_map,
                    context=context,
                )
            elif item_id in removed_item_ids:
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=item_id,
                    action="revisionCancelled",
                    actor=actor,
                    correlation_id=correlation_id,
                    order_id=order_id,
                    context=dict(base_context),
                )
            else:
                audit.write(
                    conn,
                    entity_type="planItem",
                    entity_id=item_id,
                    action="revisionUntouched",
                    actor=actor,
                    correlation_id=correlation_id,
                    order_id=order_id,
                    context=dict(base_context),
                )
        for row_id, order_id in added_rows:
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=row_id,
                action="revisionAdded",
                actor=actor,
                correlation_id=correlation_id,
                order_id=order_id,
                context=dict(base_context),
            )
        outbox_rows: list[OutboxRow] = []
        # add-four-date-model (CR-3 / CR-2): a revision-added item seeded
        # At-Risk enters At-Risk at insertion — publish its one
        # ``PlanItemAtRiskRaisedEvent`` in this same transaction, mirroring
        # the plan builder's build-time raise; the following advance
        # evaluation sees the stored ``at_risk=True`` and publishes no second
        # raise.
        for row_id in added_row_ids:
            inserted = repository.load_item(conn, row_id)
            if inserted is None or not bool(inserted.get("at_risk") or False):
                continue
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.item_at_risk_raised_spec(
                        inserted,
                        reason=_initial_at_risk_raise_reason(
                            inserted, at_risk_window_days=at_risk_window_days
                        ),
                    ),
                    correlation_id=correlation_id,
                )
            )
        updated = repository.load_plan(conn, plan_id)
        assert updated is not None
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.plan_state_change_spec(updated, previous_state=plan["state"]),
                correlation_id=correlation_id,
            )
        )
        return updated, outbox_rows

    result = db.transaction(work, provider=deps.get_provider())
    if result is None:
        winner = db.transaction(
            lambda conn: repository.load_plan(conn, plan_id),
            provider=deps.get_provider(),
        )
        assert winner is not None
        return AmendmentOutcome(plan=winner, status="already-applied")
    updated, outbox_rows = result
    _publish_outbox_rows(outbox_rows)

    # Post-commit: pre-PONR changed items receive the amend control callback
    # (the pre-send check is an optimization — the execution re-validates on
    # receipt, TM-ORCH-02).
    for entry in diff.changed:
        if entry.action == domain.DIFF_ACTION_AMEND and entry.item_id:
            _send_control_callback(entry.item_id, "amend")
    return AmendmentOutcome(plan=updated, status="applied")


# --------------------------------------------------------------------------
# Cancellation (design › D8 / Flow 3 — shared with the coordinator's branch)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CancellationOutcome:
    """The one cancellation result: ``accepted`` (the plan is ``cancelling``
    — or ``cancelled`` when every item was already terminal — with pending
    items cancelled in-transaction and pre-PONR running items sent the cancel
    control callback) or ``already-cancelled`` (the same cancellation ref
    re-enters idempotently; nothing changes, nothing is published)."""

    plan: dict[str, Any]
    status: Literal["accepted", "already-cancelled"]
    cancel_callbacks: tuple[str, ...] = ()


def apply_cancellation(
    plan_id: str,
    cancellation_ref: str,
    *,
    correlation_id: str | None = None,
    caller: Caller | None = None,
) -> CancellationOutcome:
    """Stop the plan (design › D8 / Flow 3) — the shared domain service.

    ``caller`` is the **verified** principal of the HTTP command path (the
    coordinator's async cancellation branch passes ``None`` → the component/
    ``system`` actor; design D8, threat-model T-5)."""
    correlation_id = correlation_id or _correlation_id()
    actor = audit.actor_for(caller)

    def load(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        plan = repository.load_plan(conn, plan_id)
        if plan is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND, message=f"No processFlow with id {plan_id}."
            )
        return plan, repository.load_items_for_plan(conn, plan_id)

    plan, items = db.transaction(load, provider=deps.get_provider())

    if plan["state"] == "cancelled" and plan["cancellation_ref"] == cancellation_ref:
        # A duplicate cancellation: deduped, nothing changes, nothing is
        # published.
        return CancellationOutcome(plan=plan, status="already-cancelled")

    cancellation = domain.plan_cancellation(
        plan=domain.PlanView.from_row(plan),
        items=[domain.ItemView.from_row(item) for item in items],
        cancellation_ref=cancellation_ref,
    )
    if not cancellation.applicable:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Cancellation not applicable: {cancellation.reason}",
        )

    # The plan ends ``cancelled`` once every item is terminal — counting the
    # pending items this transaction cancels (the load-time
    # ``cancellation.all_terminal`` predates those cancels).
    cancel_pending_set = set(cancellation.cancel_pending)
    finalizable = all(
        item["state"] in domain.ITEM_TERMINAL_STATES or item["id"] in cancel_pending_set
        for item in items
    )

    def work(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]] | None:
        outbox_rows: list[OutboxRow] = []
        now = _now()
        current_state = plan["state"]
        if current_state == "active":
            # The pinned machine: active → cancelling → cancelled. The plan
            # moves to ``cancelling`` and records the traceable cancellation
            # request; it ends ``cancelled`` only once every item is terminal
            # (the finalize below — for the active entry only; a re-entered
            # ``cancelling`` plan is finalized by the coordinator's roll-up
            # from the committed item rows, never re-published here).
            repository.update_plan_state(
                conn, plan_id, state="cancelling", jeopardy=plan["jeopardy"]
            )
            repository.set_plan_cancellation_ref(
                conn, plan_id, cancellation_ref=cancellation_ref
            )
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.plan_state_change_spec(
                        {**plan, "state": "cancelling"}, previous_state=current_state
                    ),
                    correlation_id=correlation_id,
                )
            )
            # add-entity-audit-trail: the plan's active → cancelling transition.
            audit.write(
                conn,
                entity_type="plan",
                entity_id=plan_id,
                action="stateChange",
                actor=actor,
                correlation_id=correlation_id,
                order_id=str(plan["product_order_id"]),
                old_values={"state": current_state},
                new_values={"state": "cancelling"},
                context={"cancellationRef": cancellation_ref},
            )
        # Pending items are cancelled in-transaction (no execution exists
        # yet); the conditional guard keeps an item that started since the
        # plan was loaded on the control-callback path.
        for item_id in cancellation.cancel_pending:
            if repository.cancel_pending_item(conn, item_id):
                item = repository.load_item(conn, item_id)
                if item is not None:
                    outbox_rows.append(
                        events.write_outbox(
                            conn,
                            events.item_state_change_spec(
                                item, previous_state="pending"
                            ),
                            correlation_id=correlation_id,
                        )
                    )
                    # add-entity-audit-trail: the item's pending → cancelled
                    # transition (in-transaction cancellation).
                    audit.write(
                        conn,
                        entity_type="planItem",
                        entity_id=item_id,
                        action="stateChange",
                        actor=actor,
                        correlation_id=correlation_id,
                        order_id=str(item["product_order_id"]),
                        old_values={"state": "pending"},
                        new_values={"state": "cancelled"},
                        context={"cancellationRef": cancellation_ref},
                    )
                    # add-four-date-model (task 3.7): the cancelled item
                    # derives ``notApplicable`` — At-Risk and Overdue clear
                    # (one ``PlanItemAtRiskClearedEvent`` reason
                    # ``not-applicable`` on a flip) and all jeopardy sources
                    # clear, in this same transaction.
                    _apply_cancellation_effects(
                        conn,
                        plan=plan,
                        item=item,
                        actor=actor,
                        correlation_id=correlation_id,
                        now=now,
                        outbox_rows=outbox_rows,
                    )
        if current_state == "active" and finalizable:
            # Every item was already terminal (or is cancelled above): the
            # plan ends ``cancelled`` now, traceable to the cancellation ref.
            repository.update_plan_state(
                conn, plan_id, state="cancelled", jeopardy=plan["jeopardy"]
            )
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.plan_state_change_spec(
                        {**plan, "state": "cancelled"}, previous_state="cancelling"
                    ),
                    correlation_id=correlation_id,
                )
            )
            # add-entity-audit-trail: the plan's cancelling → cancelled
            # transition (every item terminal).
            audit.write(
                conn,
                entity_type="plan",
                entity_id=plan_id,
                action="stateChange",
                actor=actor,
                correlation_id=correlation_id,
                order_id=str(plan["product_order_id"]),
                old_values={"state": "cancelling"},
                new_values={"state": "cancelled"},
                context={"cancellationRef": cancellation_ref},
            )
        if not outbox_rows:
            # A re-entry with nothing left to do: effect-free (a duplicate
            # cancellation changes nothing and publishes nothing).
            return None
        updated = repository.load_plan(conn, plan_id)
        assert updated is not None
        return updated, outbox_rows

    result = db.transaction(work, provider=deps.get_provider())
    if result is None:
        return CancellationOutcome(plan=plan, status="already-cancelled")
    updated, outbox_rows = result
    _publish_outbox_rows(outbox_rows)

    # Post-commit: running pre-PONR items receive the cancel control callback
    # and run their compensations (the execution re-validates on receipt —
    # TM-ORCH-02). Post-PONR items are reported upstream by the coordinator
    # (workMustStop + per-item PONR facts), never silently cancelled.
    sent: list[str] = []
    for item_id in cancellation.cancel_callbacks:
        if _send_control_callback(item_id, "cancel"):
            sent.append(item_id)
    return CancellationOutcome(
        plan=updated, status="accepted", cancel_callbacks=tuple(sent)
    )


# --------------------------------------------------------------------------
# Hold / unhold (a hold freezes progress — the ready-item rule)
# --------------------------------------------------------------------------


def apply_hold(plan_id: str, *, correlation_id: str | None = None) -> dict[str, Any]:
    """Move the plan ``active → hold``. A held plan is **frozen**: the
    ready-item computation returns nothing while the plan is not ``active``
    (an item completing during the hold does not start its dependents — the
    coordinator's advance branch enforces it from the committed row)."""
    correlation_id = correlation_id or _correlation_id()

    def load(conn: Any) -> dict[str, Any]:
        plan = repository.load_plan(conn, plan_id)
        if plan is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND, message=f"No processFlow with id {plan_id}."
            )
        return plan

    plan = db.transaction(load, provider=deps.get_provider())
    if not domain.can_transition_plan(plan["state"], "hold"):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"A plan in state '{plan['state']}' cannot be held",
        )

    def work(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]]:
        repository.set_plan_hold(conn, plan_id, state="hold", hold_reason=None)
        updated = repository.load_plan(conn, plan_id)
        assert updated is not None
        actor = audit.actor_for(current_caller())
        outbox_rows: list[OutboxRow] = [
            events.write_outbox(
                conn,
                events.plan_state_change_spec(updated, previous_state=plan["state"]),
                correlation_id=correlation_id,
            )
        ]
        # add-entity-audit-trail: the plan's active → hold transition (the
        # HTTP command path — actor = the verified operator).
        audit.write(
            conn,
            entity_type="plan",
            entity_id=plan_id,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=str(plan["product_order_id"]),
            old_values={"state": plan["state"]},
            new_values={"state": "hold"},
        )
        # add-four-date-model (task 3.7 / ADR-0043): the hold evaluates every
        # item's jeopardy sources with the plan held — the ``hold`` source
        # raises one ``PlanJeopardyRaisedEvent`` per item whose effective flag
        # flips (reason ``order-held``), in this same transaction.
        _evaluate_plan_items(
            conn,
            plan=updated,
            items=repository.load_items_for_plan(conn, plan_id),
            plan_state="hold",
            actor=actor,
            correlation_id=correlation_id,
            now=_now(),
            raise_reason="order-held",
            clear_reason="hold-released",
            outbox_rows=outbox_rows,
        )
        return updated, outbox_rows

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    _publish_outbox_rows(outbox_rows)
    return updated


def apply_unhold(plan_id: str, *, correlation_id: str | None = None) -> dict[str, Any]:
    """Move the plan ``hold → active``; the coordinator starts newly eligible
    items (the ready-item rule unfreezes)."""
    correlation_id = correlation_id or _correlation_id()

    def load(conn: Any) -> dict[str, Any]:
        plan = repository.load_plan(conn, plan_id)
        if plan is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND, message=f"No processFlow with id {plan_id}."
            )
        return plan

    plan = db.transaction(load, provider=deps.get_provider())
    if not domain.can_transition_plan(plan["state"], "active"):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"A plan in state '{plan['state']}' cannot be unheld",
        )

    def work(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]]:
        repository.set_plan_hold(conn, plan_id, state="active", hold_reason=None)
        updated = repository.load_plan(conn, plan_id)
        assert updated is not None
        actor = audit.actor_for(current_caller())
        outbox_rows: list[OutboxRow] = [
            events.write_outbox(
                conn,
                events.plan_state_change_spec(updated, previous_state=plan["state"]),
                correlation_id=correlation_id,
            )
        ]
        # add-entity-audit-trail: the plan's hold → active transition (the
        # HTTP command path — actor = the verified operator).
        audit.write(
            conn,
            entity_type="plan",
            entity_id=plan_id,
            action="stateChange",
            actor=actor,
            correlation_id=correlation_id,
            order_id=str(plan["product_order_id"]),
            old_values={"state": plan["state"]},
            new_values={"state": "active"},
        )
        # add-four-date-model (task 3.7 / ADR-0043): the release evaluates
        # every item's jeopardy sources with the plan active — the ``hold``
        # source clears and an item whose effective flag flips publishes one
        # ``PlanJeopardyClearedEvent`` (reason ``hold-released``).
        _evaluate_plan_items(
            conn,
            plan=updated,
            items=repository.load_items_for_plan(conn, plan_id),
            plan_state="active",
            actor=actor,
            correlation_id=correlation_id,
            now=_now(),
            raise_reason="order-held",
            clear_reason="hold-released",
            outbox_rows=outbox_rows,
        )
        return updated, outbox_rows

    updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
    _publish_outbox_rows(outbox_rows)
    return updated


# --------------------------------------------------------------------------
# Fallout actions (design › D7)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FalloutActionOutcome:
    """The applied action: the resolved fallout task and, for a retry whose
    execution had ended, whether the coordinator re-invoke was issued."""

    task: dict[str, Any]
    action: str
    reinvoke: bool = False


def apply_fallout_action(
    task_id: str, action: str, comment: str | None, *, correlation_id: str | None = None
) -> FalloutActionOutcome:
    """Apply one operator action to an open fallout task (design › D7).

    ``retry`` increments the attempt and re-runs the item from its failed
    step — via a ``retry`` control callback when the execution is still
    waiting, or a coordinator re-invoke with the new attempt (fresh execution
    name) when it has ended; ``skip`` marks the item skipped (the coordinator
    makes dependents eligible from the committed row); ``compensate``/
    ``cancel`` run the saga via a control callback — **pre-PONR only**.

    Each accepted action writes one audit entry in the action's state-write
    transaction (add-entity-audit-trail, design › Workflows 4): actor = the
    **verified operator**, ``context {failureReason, falloutTaskId, comment}``,
    old/new item states = the actual delivered states. The ``Idempotency-Key``
    layer returns the original result on replay without re-entering → one
    entry per accepted action (D4).
    """
    correlation_id = correlation_id or _correlation_id()
    actor = audit.actor_for(current_caller())

    def load(
        conn: Any,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        task = repository.load_fallout_task(conn, task_id)
        if task is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"No fallout task with id {task_id}.",
            )
        item = repository.load_item(conn, task["item_id"])
        if item is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"No plan item with id {task['item_id']}.",
            )
        plan = repository.load_plan(conn, task["plan_id"])
        return task, item, plan

    task, item, plan = db.transaction(load, provider=deps.get_provider())

    def _evaluate_after_action(
        conn: Any, updated_item: dict[str, Any]
    ) -> list[OutboxRow]:
        """Evaluate the item's jeopardy sources with the new item/plan state
        (add-four-date-model, task 3.7 / ADR-0043): a recovery/terminal action
        clears an effective flip (reason ``recovered``); an action leaving the
        item in fallout keeps the ``fallout`` source (reason ``fallout``)."""
        current_plan = repository.load_plan(conn, task["plan_id"]) or plan
        plan_state = str(current_plan["state"]) if current_plan else "active"
        evaluation_rows: list[OutboxRow] = []
        _evaluate_plan_items(
            conn,
            plan=current_plan,
            items=[updated_item],
            plan_state=plan_state,
            actor=actor,
            correlation_id=correlation_id,
            now=_now(),
            raise_reason="fallout",
            clear_reason="recovered",
            outbox_rows=evaluation_rows,
        )
        return evaluation_rows

    # The shared fallout-action context (design › Workflows 4): the failure
    # reason, the task id and the operator's comment — stable domain values,
    # never exception text.
    fallout_context: dict[str, Any] = {
        "failureReason": task["failure_reason"],
        "falloutTaskId": task_id,
        "comment": comment,
    }

    if task["state"] != "open":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"The fallout task is already {task['state']}",
        )
    if item["state"] != "fallout":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"The item is no longer in fallout (state '{item['state']}'); "
                "the action does not apply"
            ),
        )

    if action in ("compensate", "cancel"):
        # Pre-PONR only (the task text; the saga runs before the point of no
        # return — past it the item is reported, never changed in place).
        all_items = db.transaction(
            lambda conn: repository.load_items_for_plan(conn, task["plan_id"]),
            provider=deps.get_provider(),
        )
        position = domain.compute_ponr_position(
            item=domain.ItemView.from_row(item),
            items=[domain.ItemView.from_row(other) for other in all_items],
        )
        if position != "pre":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    f"Item {item['id']} is {position} its point of no return; "
                    f"'{action}' is accepted only before PONR"
                ),
            )
        if not item.get("callback_id"):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=(
                    "The item's execution has ended; the saga requires a "
                    "waiting execution"
                ),
            )

    if action == "retry":
        new_attempt = int(item["attempt"]) + 1

        def work(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]]:
            # Clear the execution stamp ONLY when the execution has ended (no
            # active callback_id) — the LEG3 reconciliation path. When the
            # execution is still waiting (callback_id present) the retry routes
            # through a control callback and the live execution self-heals, so
            # its stamp is kept (see repository.retry_item / _RETRY_ITEM).
            if not repository.retry_item(
                conn,
                item["id"],
                attempt=new_attempt,
                clear_execution_stamp=not item.get("callback_id"),
            ):
                raise TmfApiError(
                    TmfErrorKind.STATE_CONFLICT,
                    reason="StateConflict",
                    message="The item is no longer in fallout",
                )
            repository.resolve_fallout_task(
                conn,
                task_id,
                state="resolved",
                last_action="retry",
                action_comment=comment,
            )
            updated = repository.load_item(conn, item["id"])
            assert updated is not None
            outbox_rows: list[OutboxRow] = [
                events.write_outbox(
                    conn,
                    events.item_state_change_spec(updated, previous_state="fallout"),
                    correlation_id=correlation_id,
                )
            ]
            # add-entity-audit-trail (design › Workflows 4): the operator's
            # retry — the actual delivered transition (fallout → running),
            # actor = the verified operator.
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item["id"],
                action="retry",
                actor=actor,
                correlation_id=correlation_id,
                order_id=str(item["product_order_id"]),
                old_values={"state": "fallout"},
                new_values={"state": "running"},
                context=dict(fallout_context),
            )
            outbox_rows.extend(_evaluate_after_action(conn, updated))
            return updated, outbox_rows

        updated, outbox_rows = db.transaction(work, provider=deps.get_provider())
        _publish_outbox_rows(outbox_rows)
        # The execution is still waiting (wait-for-operator) → the retry
        # control callback; it ended → the coordinator re-invoke with the
        # new attempt (fresh execution name).
        reinvoke = not updated.get("callback_id")
        if reinvoke:
            _reinvoke_item(updated, new_attempt)
        else:
            _send_control_callback(item["id"], "retry")
        resolved_task = db.transaction(
            lambda conn: repository.load_fallout_task(conn, task_id),
            provider=deps.get_provider(),
        )
        assert resolved_task is not None
        return FalloutActionOutcome(
            task=resolved_task, action="retry", reinvoke=reinvoke
        )

    if action == "skip":

        def work_skip(conn: Any) -> tuple[dict[str, Any], list[OutboxRow]]:
            if not repository.skip_item(conn, item["id"]):
                raise TmfApiError(
                    TmfErrorKind.STATE_CONFLICT,
                    reason="StateConflict",
                    message="The item is no longer in fallout",
                )
            repository.resolve_fallout_task(
                conn,
                task_id,
                state="resolved",
                last_action="skip",
                action_comment=comment,
            )
            updated = repository.load_item(conn, item["id"])
            assert updated is not None
            outbox_rows: list[OutboxRow] = [
                events.write_outbox(
                    conn,
                    events.item_state_change_spec(updated, previous_state="fallout"),
                    correlation_id=correlation_id,
                )
            ]
            # add-entity-audit-trail (design › Workflows 4): the operator's
            # skip — the actual delivered transition (fallout → skipped; the
            # spec's "old state failed" is the item's condition, the delivered
            # state enum is ``fallout``), actor = the verified operator.
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item["id"],
                action="skip",
                actor=actor,
                correlation_id=correlation_id,
                order_id=str(item["product_order_id"]),
                old_values={"state": "fallout"},
                new_values={"state": "skipped"},
                context=dict(fallout_context),
            )
            outbox_rows.extend(_evaluate_after_action(conn, updated))
            return updated, outbox_rows

        _skipped, skip_rows = db.transaction(work_skip, provider=deps.get_provider())
        _publish_outbox_rows(skip_rows)
    else:  # compensate | cancel — the saga runs in the execution

        def work_saga(conn: Any) -> list[OutboxRow]:
            repository.resolve_fallout_task(
                conn,
                task_id,
                state="resolved",
                last_action=action,
                action_comment=comment,
            )
            # add-entity-audit-trail (design › Workflows 4): the operator's
            # compensate/cancel — the saga runs in the execution (the item's
            # compensating → compensated/cancelled transition is recorded by
            # the execution's compensation-finalize hook); this entry records
            # the operator's action, actor = the verified operator. The item
            # is in ``fallout``; no state change is delivered in this
            # transaction (no fabricated transition).
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item["id"],
                action=action,
                actor=actor,
                correlation_id=correlation_id,
                order_id=str(item["product_order_id"]),
                old_values={"state": "fallout"},
                context=dict(fallout_context),
            )
            # add-four-date-model (task 3.7 / ADR-0043): the item is still in
            # ``fallout`` — the evaluation captures the ``fallout`` source and
            # raises jeopardy once on an effective-flag flip (reason
            # ``fallout``); nothing is fabricated for the pending saga.
            current_item = repository.load_item(conn, item["id"]) or item
            return _evaluate_after_action(conn, current_item)

        saga_rows = db.transaction(work_saga, provider=deps.get_provider())
        _publish_outbox_rows(saga_rows)
        _send_control_callback(item["id"], action)

    resolved_task = db.transaction(
        lambda conn: repository.load_fallout_task(conn, task_id),
        provider=deps.get_provider(),
    )
    assert resolved_task is not None
    return FalloutActionOutcome(task=resolved_task, action=action)


# --------------------------------------------------------------------------
# Handler bodies (thin: authorize → validate → core → map)
# --------------------------------------------------------------------------


def trigger_plan_building_request(request: TmfRequest) -> TmfResponse:
    _authorize_command("ProcessFlow")
    body = _validate_body(request, PlanBuildingTriggerPayload)
    assert isinstance(body, PlanBuildingTriggerPayload)
    return TmfResponse(200, trigger_plan_building(body.serviceOrderId))


def submit_amendment_request(plan_id: str, request: TmfRequest) -> TmfResponse:
    _authorize_command("ProcessFlow", resource_id=plan_id)
    body = _validate_body(request, AmendmentPayload)
    assert isinstance(body, AmendmentPayload)
    outcome = apply_amendment(plan_id, body.revisionRef, caller=current_caller())
    if outcome.status == "rejected":
        rejection = outcome.rejection or {}
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            code="409",
            reason="AmendmentRejectedPastPONR",
            message=str(rejection.get("message", "The amendment was rejected.")),
        )
    return TmfResponse(200, reads.plan_to_resource(outcome.plan))


def submit_cancellation_request(plan_id: str, request: TmfRequest) -> TmfResponse:
    _authorize_command("ProcessFlow", resource_id=plan_id)
    body = _validate_body(request, CancellationPayload)
    assert isinstance(body, CancellationPayload)
    outcome = apply_cancellation(plan_id, body.cancellationRef, caller=current_caller())
    return TmfResponse(200, reads.plan_to_resource(outcome.plan))


def hold_request(plan_id: str, request: TmfRequest) -> TmfResponse:
    _authorize_command("ProcessFlow", resource_id=plan_id)
    return TmfResponse(200, reads.plan_to_resource(apply_hold(plan_id)))


def unhold_request(plan_id: str, request: TmfRequest) -> TmfResponse:
    _authorize_command("ProcessFlow", resource_id=plan_id)
    return TmfResponse(200, reads.plan_to_resource(apply_unhold(plan_id)))


def act_on_fallout_task_request(task_id: str, request: TmfRequest) -> TmfResponse:
    _authorize_command("FalloutTask", resource_id=task_id)
    body = _validate_body(request, FalloutActionPayload)
    assert isinstance(body, FalloutActionPayload)
    outcome = apply_fallout_action(task_id, body.action, body.comment)
    return TmfResponse(200, reads.fallout_to_resource(outcome.task))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; Idempotency-Key required on
# every command — the gateway replays the original status+body)
# --------------------------------------------------------------------------

trigger_plan_building_handler = tmf_handler(
    trigger_plan_building_request,
    idempotency=IdempotencySpec(required=True),
    handler_name="planBuildingTrigger.create",
    auth=config.auth_config(),
)


def _amendment_core(request: TmfRequest) -> TmfResponse:
    plan_id = reads.path_id(request, "processFlow")
    if plan_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return submit_amendment_request(plan_id, request)


def _cancellation_core(request: TmfRequest) -> TmfResponse:
    plan_id = reads.path_id(request, "processFlow")
    if plan_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return submit_cancellation_request(plan_id, request)


def _hold_core(request: TmfRequest) -> TmfResponse:
    plan_id = reads.path_id(request, "processFlow")
    if plan_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return hold_request(plan_id, request)


def _unhold_core(request: TmfRequest) -> TmfResponse:
    plan_id = reads.path_id(request, "processFlow")
    if plan_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return unhold_request(plan_id, request)


def _fallout_action_core(request: TmfRequest) -> TmfResponse:
    task_id = reads.path_id(request, "falloutTask")
    if task_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return act_on_fallout_task_request(task_id, request)


submit_amendment_handler = tmf_handler(
    _amendment_core,
    idempotency=IdempotencySpec(required=True),
    handler_name="processFlow.amendment",
    auth=config.auth_config(),
)

submit_cancellation_handler = tmf_handler(
    _cancellation_core,
    idempotency=IdempotencySpec(required=True),
    handler_name="processFlow.cancellation",
    auth=config.auth_config(),
)

hold_process_flow_handler = tmf_handler(
    _hold_core,
    idempotency=IdempotencySpec(required=True),
    handler_name="processFlow.hold",
    auth=config.auth_config(),
)

unhold_process_flow_handler = tmf_handler(
    _unhold_core,
    idempotency=IdempotencySpec(required=True),
    handler_name="processFlow.unhold",
    auth=config.auth_config(),
)

act_on_fallout_task_handler = tmf_handler(
    _fallout_action_core,
    idempotency=IdempotencySpec(required=True),
    handler_name="falloutTask.action",
    auth=config.auth_config(),
)
