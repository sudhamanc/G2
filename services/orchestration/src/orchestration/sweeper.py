"""The ``orchestration.sweeper`` Lambda — EventBridge Scheduler reconciliation
(rate 5 min; design › D6/D7, ADRs 0034/0037/0038).

Three passes in order over the active/hold plans (keyset pagination on id,
page 50, 60 s budget):

1. **Reconciliation and lazy backfill** — reads the current product order once
   per active plan over M2M (``PRODUCT_ORDERING_BASE_URL``; board m-3347),
   repairs the plan snapshot (``acceptance_date`` from ``creationDate``,
   ``lead_time_days`` from the scheduling-defaults reader when NULL,
   ``product_dependencies`` from the order's item relationships) and the items'
   requested/committed dates, then evaluates the date/derived/jeopardy diff and
   writes the same transition events as the coordinator's date-refresh branch
   (``PlanItemDateChangeEvent``, ``PlanItemAtRisk*``, ``PlanJeopardy*`` and the
   jeopardy audits). A read failure for one plan is logged and absorbed.
2. **Derived-date and jeopardy diff** — evaluates the non-final items of the
   same plans with ``galaxy_common.scheduling`` and the live at-risk window,
   persists only changed values and writes transition events only when a
   value differs. The timer threshold (``GALAXY_JEOPARDY_RISK_THRESHOLD``,
   default 0.2) is keyed to ``sla_basis_date`` (not the requested alias);
   time-derived sources clear when the basis date arrives (Overdue).
3. **Re-invoke unconfirmed starts** — the delivered D3 safety net (``running``
   with ``execution_arn`` NULL); the execution name and state guard make the
   re-invoke safe.

Every raise/clear/date-change commits with its outbox row; publication is
post-commit with absorbed failure. Structured logs carry identifiers, counts
and the correlation id only — never payload bodies or secrets.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from galaxy_common import db
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.scheduling import (
    CLASSIFIED_FINAL_PLAN_ITEM_STATES,
    NOT_APPLICABLE_STATES,
    ItemFacts,
    PlanItemFacts,
    derive_plan_item,
    plan_item_forecasts,
)
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    get_scheduling_defaults,
)
from orchestration import audit, deps, events, repository

__all__ = ["DEFAULT_RISK_THRESHOLD", "PAGE_SIZE", "handler"]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The default risk threshold: the SLA basis date − 20% of the item's window.
DEFAULT_RISK_THRESHOLD = 0.2

#: Keyset pagination page size over the active/hold plans (design › Workflows).
PAGE_SIZE = 50

#: The per-invocation sweep budget (task 3.9 — 60 s / 512 MB).
_PASS_BUDGET_SECONDS = 60.0

#: The plan states swept by the reconciliation and derived-date passes.
_ACTIVE_PLAN_STATES = ["active", "hold"]

#: The product order relationship types that make one product a prerequisite
#: of another (same vocabulary as the plan builder's snapshot).
_DEPENDENCY_RELATIONSHIP_TYPES = frozenset({"reliesOn", "dependsOn"})

#: The plan page gates (keyset on id): ``state = ANY(%s)`` is fixed SQL and
#: every value is a bound parameter (TM-ORCH-09). ``id > %s`` is omitted on the
#: first page (uuid comparison has no empty-string sentinel).
_SELECT_ACTIVE_PLAN_PAGE_FIRST = (
    "SELECT id, product_order_id FROM orchestration_plan "
    "WHERE state = ANY(%s) ORDER BY id LIMIT %s"
)
_SELECT_ACTIVE_PLAN_PAGE_AFTER = (
    "SELECT id, product_order_id FROM orchestration_plan "
    "WHERE state = ANY(%s) AND id > %s ORDER BY id LIMIT %s"
)


def _now() -> datetime:
    """The sweep evaluation instant (tests freeze this seam)."""
    return datetime.now(UTC)


def _risk_threshold() -> float:
    raw = os.environ.get("GALAXY_JEOPARDY_RISK_THRESHOLD", "")
    try:
        return float(raw) if raw else DEFAULT_RISK_THRESHOLD
    except ValueError:
        return DEFAULT_RISK_THRESHOLD


def _parse_datetime(value: Any) -> datetime | None:
    """Parse a stored/order date-time to a tz-aware UTC instant."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _effective_requested(item: dict[str, Any]) -> datetime | None:
    """The stored requested date — the canonical column, else the retained
    ``due_date`` alias for pre-four-date rows."""
    requested = _parse_datetime(item.get("requested_date"))
    if requested is None:
        requested = _parse_datetime(item.get("due_date"))
    return requested


def _product_ordering_client() -> Any:
    """The product-order read client for the reconciliation pass.

    The orchestration stack wires ``PRODUCT_ORDERING_BASE_URL`` on this
    function (design › Configuration; board m-3347) — the shared deps factory
    reads the coordinator's ``GALAXY_PRODUCT_ORDERING_API_URL``, which the
    sweeper does not carry. The sweeper therefore builds its bounded read
    client from its own ``PRODUCT_ORDERING_BASE_URL``; when that env var is
    absent (unit tests / alternate wiring) the shared deps seam resolves an
    injected client or the coordinator-style factory. The base URL is fixed
    stack configuration (never request/event derived — no SSRF surface)."""
    base_url = os.environ.get("PRODUCT_ORDERING_BASE_URL", "").strip()
    if base_url:
        from orchestration import upstream_client

        return upstream_client.ProductOrderingClient(base_url=base_url)
    return deps.get_product_ordering_client()


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _within_budget(started_at: float) -> bool:
    return time.monotonic() - started_at < _PASS_BUDGET_SECONDS


def _iter_active_plans(started_at: float) -> Iterator[tuple[str, str]]:
    """Yield ``(plan_id, product_order_id)`` of the active/hold plans in keyset
    order (page 50), stopping when the invocation budget is exhausted."""
    cursor: str | None = None
    while True:
        if not _within_budget(started_at):
            _logger.warning(
                "sweeper pass budget reached; remaining plans deferred",
                extra={"phase": "pagination"},
            )
            return
        if cursor is None:
            sql = _SELECT_ACTIVE_PLAN_PAGE_FIRST
            params: tuple[Any, ...] = (_ACTIVE_PLAN_STATES, PAGE_SIZE)
        else:
            sql = _SELECT_ACTIVE_PLAN_PAGE_AFTER
            params = (_ACTIVE_PLAN_STATES, cursor, PAGE_SIZE)

        def load_page(
            conn: Executor,
            *,
            statement: str = sql,
            values: tuple[Any, ...] = params,
        ) -> list[tuple[Any, ...]]:
            return _rows_of(conn.execute(statement, values))

        rows = db.transaction(load_page, provider=deps.get_provider())
        if not rows:
            return
        for row in rows:
            yield str(row[0]), str(row[1])
        if len(rows) < PAGE_SIZE:
            return
        cursor = str(rows[-1][0])


# --------------------------------------------------------------------------
# Pure derivation helpers
# --------------------------------------------------------------------------


def _product_dependencies(order: dict[str, Any]) -> list[dict[str, str]]:
    """The order's product dependency edge snapshot (same shape and rules as
    the plan builder): ``{itemId, dependsOnItemId, relationshipType}`` for
    every ``reliesOn``/``dependsOn`` relationship between items present on the
    order."""
    items = [
        item
        for item in order.get("productOrderItem") or []
        if isinstance(item, dict) and item.get("id")
    ]
    present = {str(item["id"]) for item in items}
    edges: list[dict[str, str]] = []
    for item in items:
        item_id = str(item["id"])
        for relationship in item.get("productOrderItemRelationship") or []:
            if not isinstance(relationship, dict):
                continue
            relationship_type = relationship.get("relationshipType")
            related_id = relationship.get("id")
            if (
                not isinstance(relationship_type, str)
                or relationship_type not in _DEPENDENCY_RELATIONSHIP_TYPES
                or related_id is None
            ):
                continue
            related = str(related_id)
            if not related or related not in present:
                continue
            edges.append(
                {
                    "itemId": item_id,
                    "dependsOnItemId": related,
                    "relationshipType": relationship_type,
                }
            )
    return edges


def _canonical_edges(edges: Any) -> list[tuple[str, str, str]]:
    result: list[tuple[str, str, str]] = []
    if not isinstance(edges, list):
        return result
    for edge in edges:
        if isinstance(edge, dict):
            result.append(
                (
                    str(edge.get("itemId") or ""),
                    str(edge.get("dependsOnItemId") or ""),
                    str(edge.get("relationshipType") or ""),
                )
            )
    return sorted(result)


def _products(dependencies: Sequence[dict[str, Any]]) -> dict[str, tuple[str, ...]]:
    mapping: dict[str, list[str]] = {}
    for edge in dependencies:
        item_id = edge.get("itemId")
        depends_on = edge.get("dependsOnItemId")
        relationship_type = edge.get("relationshipType")
        if (
            item_id
            and depends_on
            and relationship_type in _DEPENDENCY_RELATIONSHIP_TYPES
        ):
            mapping.setdefault(str(item_id), []).append(str(depends_on))
    return {key: tuple(values) for key, values in mapping.items()}


def _item_product_key(item: dict[str, Any]) -> str:
    product_item_id = item.get("product_order_item_id")
    if product_item_id:
        return str(product_item_id)
    return f"service-order-item:{item.get('service_order_item_id')}"


def _compute_forecasts(
    *,
    acceptance_date: datetime | None,
    lead_time_days: int,
    dependencies: Sequence[dict[str, Any]],
    items: Sequence[dict[str, Any]],
) -> dict[str, datetime | None]:
    """Recompute every plan item's forecast from the snapshot and the item/
    product dependency graphs (``galaxy_common.scheduling.plan_item_forecasts``;
    never mutates, deterministic)."""
    products = _products(dependencies)
    item_dependencies = {
        str(item["id"]): tuple(str(dep) for dep in (item.get("depends_on") or []))
        for item in items
    }
    item_facts = [
        ItemFacts(
            key=str(item["id"]),
            product_key=_item_product_key(item),
            state=str(item.get("state") or "") or None,
            forecast_date=_parse_datetime(item.get("forecast_date")),
            actual_date=_parse_datetime(item.get("actual_date")),
        )
        for item in items
    ]
    return plan_item_forecasts(
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        dependencies=item_dependencies,
        products=products,
        items=item_facts,
    )


def _plan_context(
    plan: dict[str, Any], defaults: SchedulingDefaults
) -> tuple[datetime | None, int, list[dict[str, Any]]]:
    acceptance_date = _parse_datetime(plan.get("acceptance_date"))
    snapshot_lead = plan.get("lead_time_days")
    lead_time_days = (
        snapshot_lead
        if isinstance(snapshot_lead, int) and not isinstance(snapshot_lead, bool)
        else defaults.default_lead_time_days
    )
    raw_dependencies = plan.get("product_dependencies")
    dependencies = (
        [edge for edge in raw_dependencies if isinstance(edge, dict)]
        if isinstance(raw_dependencies, list)
        else []
    )
    return acceptance_date, lead_time_days, dependencies


def _raise_jeopardy_reason(
    previous_sources: tuple[bool, bool, bool, bool],
    new_sources: tuple[bool, bool, bool, bool],
) -> str:
    _prev_step, prev_slippage, prev_hold, prev_fallout = previous_sources
    step, slippage, hold, fallout = new_sources
    if hold and not prev_hold:
        return "order-held"
    if fallout and not prev_fallout:
        return "fallout"
    if slippage and not prev_slippage:
        return "forecast-slippage"
    if step and not _prev_step:
        return "sweeper-threshold"
    return "sweeper-threshold"


def _clear_jeopardy_reason(
    previous_sources: tuple[bool, bool, bool, bool],
    new_sources: tuple[bool, bool, bool, bool],
    *,
    overdue: bool,
) -> str:
    prev_step, prev_slippage, prev_hold, prev_fallout = previous_sources
    _step, slippage, hold, fallout = new_sources
    if overdue and (prev_step or prev_slippage):
        return "overdue-basis-arrived"
    if prev_hold and not hold:
        return "hold-released"
    if prev_fallout and not fallout:
        return "recovered"
    if prev_slippage and not slippage:
        return "recovered"
    if prev_step and not _step:
        return "recovered"
    return "recovered"


def _at_risk_raise_reason(
    effective_forecast: datetime | None, basis: datetime | None
) -> str:
    if (
        effective_forecast is not None
        and basis is not None
        and effective_forecast > basis
    ):
        return "forecast-past-basis"
    return "forecast-within-window"


def _at_risk_clear_reason(*, state: str, overdue: bool, committed_changed: bool) -> str:
    if state == "completed":
        return "completed"
    if state in NOT_APPLICABLE_STATES:
        return "not-applicable"
    if overdue:
        return "basis-arrived-overdue"
    if committed_changed:
        return "committed-date-extended"
    return "window-reconfigured"


@dataclass(frozen=True)
class _ItemEvaluation:
    """The evaluated values of one plan item (pure result, no I/O)."""

    requested_date: datetime | None
    committed_date: datetime | None
    forecast_date: datetime | None
    actual_date: datetime | None
    sla_basis_date: datetime | None
    sla_basis_source: str | None
    at_risk: bool
    overdue: bool
    derived_status: str
    step_timer_jeopardy: bool
    slippage_jeopardy: bool
    hold_jeopardy: bool
    fallout_jeopardy: bool
    effective_jeopardy: bool
    reason: str | None
    dates_changed: bool
    derived_changed: bool
    sources_changed: bool
    effective_changed: bool
    at_risk_raise_reason: str | None
    at_risk_clear_reason: str | None
    raise_reason: str | None
    clear_reason: str | None


def _evaluate_item(
    *,
    item: dict[str, Any],
    plan_state: str,
    acceptance_date: datetime | None,
    lead_time_days: int,
    requested_date: datetime | None,
    committed_date: datetime | None,
    forecast_date: datetime | None,
    now: datetime,
    at_risk_window_days: int,
    risk_fraction: float,
) -> _ItemEvaluation:
    """Evaluate one item with the shared rules and the live at-risk window;
    diff the computed values against the stored row (pure)."""
    state = str(item.get("state") or "")
    final = state in CLASSIFIED_FINAL_PLAN_ITEM_STATES
    stored_requested = _effective_requested(item)
    stored_committed = _parse_datetime(item.get("committed_date"))
    stored_forecast = _parse_datetime(item.get("forecast_date"))
    stored_actual = _parse_datetime(item.get("actual_date"))
    stored_basis = _parse_datetime(item.get("sla_basis_date"))
    stored_source = item.get("sla_basis_source")
    stored_at_risk = bool(item.get("at_risk") or False)
    stored_overdue = bool(item.get("overdue") or False)
    stored_status = item.get("derived_status")
    stored_step_timer = bool(item.get("step_timer_jeopardy") or False)
    stored_slippage = bool(item.get("slippage_jeopardy") or False)
    stored_hold = bool(item.get("hold_jeopardy") or False)
    stored_fallout = bool(item.get("fallout_jeopardy") or False)
    stored_effective = bool(item.get("jeopardy") or False)
    stored_reason = item.get("jeopardy_reason")
    # A pre-four-date row carries only the effective jeopardy flag: reads map
    # it to the stepTimer source until the sweeper backfills the source flags
    # (same convention as reads._jeopardy_sources).
    legacy_jeopardy = stored_effective and not (
        stored_step_timer or stored_slippage or stored_hold or stored_fallout
    )
    previous_sources = (
        stored_step_timer or legacy_jeopardy,
        stored_slippage,
        stored_hold,
        stored_fallout,
    )

    derived = derive_plan_item(
        facts=PlanItemFacts(
            state=state or None,
            acceptance_date=acceptance_date,
            lead_time_days=lead_time_days,
            committed_date=committed_date,
            forecast_date=forecast_date,
            actual_date=stored_actual,
        ),
        now=now,
        at_risk_window_days=at_risk_window_days,
    )
    # Preserve a stored basis when no basis can be derived (unreconciled
    # legacy row whose snapshot is still NULL) instead of wiping it.
    new_basis = (
        derived.sla_basis_date if derived.sla_basis_date is not None else stored_basis
    )
    new_source = (
        derived.sla_basis_source.value
        if derived.sla_basis_source is not None
        else stored_source
    )
    new_at_risk = derived.at_risk
    new_overdue = derived.overdue
    new_status = (
        derived.derived_status.value
        if derived.derived_status is not None
        else (stored_status or "onTrack")
    )
    effective_forecast = derived.effective_forecast_date
    slippage = (
        not final
        and not new_overdue
        and effective_forecast is not None
        and new_basis is not None
        and effective_forecast > new_basis
    )
    threshold_raised = False
    if not final and not new_overdue and new_basis is not None:
        created_at = _parse_datetime(item.get("created_at"))
        if created_at is None:
            threshold = new_basis
        else:
            window_seconds = (new_basis - created_at).total_seconds()
            threshold = new_basis - timedelta(
                seconds=max(0.0, risk_fraction) * window_seconds
            )
        threshold_raised = now >= threshold
    step_timer = (
        (stored_step_timer or legacy_jeopardy or threshold_raised)
        and not final
        and not new_overdue
    )
    hold = plan_state == "hold" and not final
    fallout = state == "fallout" and not final
    new_effective = step_timer or slippage or hold or fallout
    new_sources = (step_timer, slippage, hold, fallout)

    effective_changed = new_effective != stored_effective
    raise_reason: str | None = None
    clear_reason: str | None = None
    if effective_changed and new_effective:
        raise_reason = _raise_jeopardy_reason(previous_sources, new_sources)
        new_reason: str | None = raise_reason
    elif effective_changed:
        clear_reason = _clear_jeopardy_reason(
            previous_sources, new_sources, overdue=new_overdue
        )
        new_reason = None
    else:
        new_reason = stored_reason

    at_risk_raise_reason: str | None = None
    at_risk_clear_reason: str | None = None
    if new_at_risk and not stored_at_risk:
        at_risk_raise_reason = _at_risk_raise_reason(effective_forecast, new_basis)
    elif not new_at_risk and stored_at_risk:
        at_risk_clear_reason = _at_risk_clear_reason(
            state=state,
            overdue=new_overdue,
            committed_changed=committed_date != stored_committed,
        )

    dates_changed = (
        requested_date != stored_requested
        or committed_date != stored_committed
        or forecast_date != stored_forecast
        or new_basis != stored_basis
        or new_source != stored_source
    )
    derived_changed = (
        new_at_risk != stored_at_risk
        or new_overdue != stored_overdue
        or new_status != stored_status
    )
    sources_changed = new_sources != previous_sources or new_reason != stored_reason

    return _ItemEvaluation(
        requested_date=requested_date,
        committed_date=committed_date,
        forecast_date=forecast_date,
        actual_date=stored_actual,
        sla_basis_date=new_basis,
        sla_basis_source=new_source,
        at_risk=new_at_risk,
        overdue=new_overdue,
        derived_status=new_status,
        step_timer_jeopardy=step_timer,
        slippage_jeopardy=slippage,
        hold_jeopardy=hold,
        fallout_jeopardy=fallout,
        effective_jeopardy=new_effective,
        reason=new_reason,
        dates_changed=dates_changed,
        derived_changed=derived_changed,
        sources_changed=sources_changed,
        effective_changed=effective_changed,
        at_risk_raise_reason=at_risk_raise_reason,
        at_risk_clear_reason=at_risk_clear_reason,
        raise_reason=raise_reason,
        clear_reason=clear_reason,
    )


# --------------------------------------------------------------------------
# In-transaction diff apply
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _ApplyResult:
    outbox_rows: list[OutboxRow]
    dates_changed: bool
    at_risk_raised: bool
    at_risk_cleared: bool
    jeopardy_raised: bool
    jeopardy_cleared: bool


def _apply_item(
    conn: Executor,
    *,
    item: dict[str, Any],
    evaluation: _ItemEvaluation,
    correlation_id: str,
    order_id: str,
    now: datetime,
    risk_fraction: float,
) -> _ApplyResult:
    """Persist only the values that changed and write the transition events
    (date change, at-risk raise/clear, jeopardy raise/clear + audit) in the
    caller's transaction. Exactly one event per transition."""
    item_id = str(item["id"])
    outbox_rows: list[OutboxRow] = []
    if evaluation.dates_changed:
        repository.update_item_four_dates(
            conn,
            item_id,
            requested_date=evaluation.requested_date,
            committed_date=evaluation.committed_date,
            forecast_date=evaluation.forecast_date,
            actual_date=evaluation.actual_date,
            sla_basis_date=evaluation.sla_basis_date,
            sla_basis_source=evaluation.sla_basis_source,
        )
    if evaluation.derived_changed:
        repository.update_item_derived_status(
            conn,
            item_id,
            at_risk=evaluation.at_risk,
            overdue=evaluation.overdue,
            derived_status=evaluation.derived_status,
        )
    if evaluation.sources_changed:
        repository.update_item_jeopardy_sources(
            conn,
            item_id,
            step_timer_jeopardy=evaluation.step_timer_jeopardy,
            slippage_jeopardy=evaluation.slippage_jeopardy,
            hold_jeopardy=evaluation.hold_jeopardy,
            fallout_jeopardy=evaluation.fallout_jeopardy,
            jeopardy_reason=evaluation.reason,
        )
    if evaluation.effective_changed:
        repository.set_item_jeopardy(
            conn,
            item_id,
            jeopardy=evaluation.effective_jeopardy,
            raised_at=now if evaluation.effective_jeopardy else None,
        )

    updated_item: dict[str, Any] = {
        **item,
        "requested_date": evaluation.requested_date,
        "due_date": evaluation.requested_date,
        "committed_date": evaluation.committed_date,
        "forecast_date": evaluation.forecast_date,
        "actual_date": evaluation.actual_date,
        "sla_basis_date": evaluation.sla_basis_date,
        "sla_basis_source": evaluation.sla_basis_source,
        "derived_status": evaluation.derived_status,
        "at_risk": evaluation.at_risk,
        "overdue": evaluation.overdue,
    }

    if evaluation.dates_changed:
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.item_date_change_spec(updated_item),
                correlation_id=correlation_id,
            )
        )

    at_risk_before = bool(item.get("at_risk") or False)
    at_risk_raised = evaluation.at_risk and not at_risk_before
    at_risk_cleared = not evaluation.at_risk and at_risk_before
    if at_risk_raised:
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.item_at_risk_raised_spec(
                    updated_item,
                    reason=evaluation.at_risk_raise_reason or "forecast-past-basis",
                ),
                correlation_id=correlation_id,
            )
        )
    elif at_risk_cleared:
        outbox_rows.append(
            events.write_outbox(
                conn,
                events.item_at_risk_cleared_spec(
                    updated_item,
                    reason=evaluation.at_risk_clear_reason or "window-reconfigured",
                ),
                correlation_id=correlation_id,
            )
        )

    jeopardy_raised = False
    jeopardy_cleared = False
    if evaluation.effective_changed:
        if evaluation.effective_jeopardy:
            reason = evaluation.raise_reason or "sweeper-threshold"
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.jeopardy_raised_spec(updated_item, reason=reason),
                    correlation_id=correlation_id,
                )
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
                    "reason": reason,
                    "riskThreshold": risk_fraction,
                    "slaBasisDate": _iso(evaluation.sla_basis_date),
                },
            )
            jeopardy_raised = True
        else:
            reason = evaluation.clear_reason or "recovered"
            outbox_rows.append(
                events.write_outbox(
                    conn,
                    events.jeopardy_cleared_spec(updated_item, reason=reason),
                    correlation_id=correlation_id,
                )
            )
            audit.write(
                conn,
                entity_type="planItem",
                entity_id=item_id,
                action="jeopardyCleared",
                actor=audit.system_actor(),
                correlation_id=correlation_id,
                order_id=order_id,
                old_values={"jeopardy": True},
                new_values={"jeopardy": False},
                context={"reason": reason},
            )
            jeopardy_cleared = True

    return _ApplyResult(
        outbox_rows=outbox_rows,
        dates_changed=evaluation.dates_changed,
        at_risk_raised=at_risk_raised,
        at_risk_cleared=at_risk_cleared,
        jeopardy_raised=jeopardy_raised,
        jeopardy_cleared=jeopardy_cleared,
    )


def _record_transitions(
    transitions: dict[str, int],
    raised: list[str],
    cleared: list[str],
    item_id: str,
    result: _ApplyResult,
) -> None:
    if result.dates_changed:
        transitions["PlanItemDateChangeEvent"] = (
            transitions.get("PlanItemDateChangeEvent", 0) + 1
        )
    if result.at_risk_raised:
        transitions["PlanItemAtRiskRaisedEvent"] = (
            transitions.get("PlanItemAtRiskRaisedEvent", 0) + 1
        )
    if result.at_risk_cleared:
        transitions["PlanItemAtRiskClearedEvent"] = (
            transitions.get("PlanItemAtRiskClearedEvent", 0) + 1
        )
    if result.jeopardy_raised:
        transitions["PlanJeopardyRaisedEvent"] = (
            transitions.get("PlanJeopardyRaisedEvent", 0) + 1
        )
        raised.append(item_id)
    if result.jeopardy_cleared:
        transitions["PlanJeopardyClearedEvent"] = (
            transitions.get("PlanJeopardyClearedEvent", 0) + 1
        )
        cleared.append(item_id)


def _merge_transitions(*mappings: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for mapping in mappings:
        for event_type, count in mapping.items():
            merged[event_type] = merged.get(event_type, 0) + count
    return merged


# --------------------------------------------------------------------------
# Per-plan work functions (each runs in one transaction)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _WorkResult:
    outbox_rows: list[OutboxRow]
    repairs: int
    transitions: dict[str, int]
    raised: list[str]
    cleared: list[str]


@dataclass
class _PassOutcome:
    plans_evaluated: int = 0
    repairs: int = 0
    transitions: dict[str, int] = field(default_factory=dict)
    raised: list[str] = field(default_factory=list)
    cleared: list[str] = field(default_factory=list)


def _reconcile_plan(
    conn: Executor,
    *,
    plan_id: str,
    order: dict[str, Any],
    defaults: SchedulingDefaults,
    now: datetime,
    risk_fraction: float,
    correlation_id: str,
) -> _WorkResult | None:
    """Pass 1 per-plan transaction: repair the snapshot and the requested/
    committed dates from the order read and apply the same transition diff as
    the date-refresh branch (one event per transition)."""
    plan_row = repository.load_plan(conn, plan_id)
    if plan_row is None:
        return None
    items = repository.load_items_for_plan(conn, plan_id)
    stored_acceptance = _parse_datetime(plan_row.get("acceptance_date"))
    stored_lead_raw = plan_row.get("lead_time_days")
    stored_lead = (
        stored_lead_raw
        if isinstance(stored_lead_raw, int) and not isinstance(stored_lead_raw, bool)
        else None
    )
    stored_deps_raw = plan_row.get("product_dependencies")
    stored_deps = (
        [edge for edge in stored_deps_raw if isinstance(edge, dict)]
        if isinstance(stored_deps_raw, list)
        else []
    )
    order_acceptance = _parse_datetime(order.get("creationDate"))
    new_acceptance = (
        order_acceptance if order_acceptance is not None else stored_acceptance
    )
    new_lead = (
        stored_lead if stored_lead is not None else defaults.default_lead_time_days
    )
    new_deps = _product_dependencies(order)
    snapshot_changed = (
        new_acceptance != stored_acceptance
        or new_lead != stored_lead
        or _canonical_edges(new_deps) != _canonical_edges(stored_deps)
    )
    order_requested = _parse_datetime(order.get("requestedCompletionDate"))
    order_committed = _parse_datetime(order.get("expectedCompletionDate"))
    dates_differ = any(
        order_requested != _effective_requested(item)
        or order_committed != _parse_datetime(item.get("committed_date"))
        for item in items
    )
    if not snapshot_changed and not dates_differ:
        return _WorkResult([], 0, {}, [], [])

    forecasts = _compute_forecasts(
        acceptance_date=new_acceptance,
        lead_time_days=new_lead,
        dependencies=new_deps,
        items=items,
    )
    outbox_rows: list[OutboxRow] = []
    repairs = 1 if snapshot_changed else 0
    transitions: dict[str, int] = {}
    raised: list[str] = []
    cleared: list[str] = []
    if snapshot_changed:
        repository.update_plan_snapshot(
            conn,
            plan_id,
            acceptance_date=new_acceptance,
            lead_time_days=new_lead,
            product_dependencies=new_deps,
        )
    plan_state = str(plan_row.get("state") or "active")
    order_id = str(plan_row.get("product_order_id") or "")
    for item in items:
        item_id = str(item["id"])
        state = str(item.get("state") or "")
        stored_forecast = _parse_datetime(item.get("forecast_date"))
        computed_forecast = forecasts.get(item_id)
        if state in CLASSIFIED_FINAL_PLAN_ITEM_STATES:
            new_forecast = stored_forecast
        else:
            new_forecast = (
                computed_forecast if computed_forecast is not None else stored_forecast
            )
        evaluation = _evaluate_item(
            item=item,
            plan_state=plan_state,
            acceptance_date=new_acceptance,
            lead_time_days=new_lead,
            requested_date=order_requested,
            committed_date=order_committed,
            forecast_date=new_forecast,
            now=now,
            at_risk_window_days=defaults.at_risk_window_days,
            risk_fraction=risk_fraction,
        )
        apply_result = _apply_item(
            conn,
            item=item,
            evaluation=evaluation,
            correlation_id=correlation_id,
            order_id=str(item.get("product_order_id") or order_id),
            now=now,
            risk_fraction=risk_fraction,
        )
        outbox_rows.extend(apply_result.outbox_rows)
        _record_transitions(transitions, raised, cleared, item_id, apply_result)
        if apply_result.dates_changed:
            repairs += 1
    return _WorkResult(outbox_rows, repairs, transitions, raised, cleared)


def _derive_plan(
    conn: Executor,
    *,
    plan_id: str,
    defaults: SchedulingDefaults,
    now: datetime,
    risk_fraction: float,
    correlation_id: str,
) -> _WorkResult | None:
    """Pass 2 per-plan transaction: evaluate the non-final items with the
    shared module and the live window; diff and persist only changes."""
    plan_row = repository.load_plan(conn, plan_id)
    if plan_row is None:
        return None
    items = repository.load_items_for_plan(conn, plan_id)
    acceptance_date, lead_time_days, dependencies = _plan_context(plan_row, defaults)
    forecasts = _compute_forecasts(
        acceptance_date=acceptance_date,
        lead_time_days=lead_time_days,
        dependencies=dependencies,
        items=items,
    )
    plan_state = str(plan_row.get("state") or "active")
    order_id = str(plan_row.get("product_order_id") or "")
    outbox_rows: list[OutboxRow] = []
    transitions: dict[str, int] = {}
    raised: list[str] = []
    cleared: list[str] = []
    for item in items:
        state = str(item.get("state") or "")
        if state in CLASSIFIED_FINAL_PLAN_ITEM_STATES:
            continue
        item_id = str(item["id"])
        stored_requested = _effective_requested(item)
        stored_committed = _parse_datetime(item.get("committed_date"))
        stored_forecast = _parse_datetime(item.get("forecast_date"))
        computed_forecast = forecasts.get(item_id)
        new_forecast = (
            computed_forecast if computed_forecast is not None else stored_forecast
        )
        evaluation = _evaluate_item(
            item=item,
            plan_state=plan_state,
            acceptance_date=acceptance_date,
            lead_time_days=lead_time_days,
            requested_date=stored_requested,
            committed_date=stored_committed,
            forecast_date=new_forecast,
            now=now,
            at_risk_window_days=defaults.at_risk_window_days,
            risk_fraction=risk_fraction,
        )
        apply_result = _apply_item(
            conn,
            item=item,
            evaluation=evaluation,
            correlation_id=correlation_id,
            order_id=str(item.get("product_order_id") or order_id),
            now=now,
            risk_fraction=risk_fraction,
        )
        outbox_rows.extend(apply_result.outbox_rows)
        _record_transitions(transitions, raised, cleared, item_id, apply_result)
    return _WorkResult(outbox_rows, 0, transitions, raised, cleared)


# --------------------------------------------------------------------------
# The three passes
# --------------------------------------------------------------------------


def _pass_reconcile(
    *,
    correlation_id: str,
    now: datetime,
    defaults: SchedulingDefaults,
    risk_fraction: float,
    started_at: float,
) -> _PassOutcome:
    outcome = _PassOutcome()
    try:
        client = _product_ordering_client()
    except Exception as exc:  # noqa: BLE001 — a missing read seam is absorbed
        _logger.warning(
            "reconciliation order client unavailable; pass skipped",
            extra={"failure": type(exc).__name__},
        )
        return outcome
    for plan_id, product_order_id in _iter_active_plans(started_at):
        if not _within_budget(started_at):
            _logger.warning(
                "sweeper pass budget reached; remaining plans deferred",
                extra={"phase": "reconcile"},
            )
            break
        try:
            order = client.get_product_order(product_order_id)
        except Exception as exc:  # noqa: BLE001 — one plan's read is absorbed
            _logger.warning(
                "reconciliation order read failed; absorbed",
                extra={
                    "planId": plan_id,
                    "orderId": product_order_id,
                    "failure": type(exc).__name__,
                },
            )
            continue

        def reconcile_work(
            conn: Executor,
            *,
            current_plan_id: str = plan_id,
            current_order: dict[str, Any] = order,
        ) -> _WorkResult | None:
            return _reconcile_plan(
                conn,
                plan_id=current_plan_id,
                order=current_order,
                defaults=defaults,
                now=now,
                risk_fraction=risk_fraction,
                correlation_id=correlation_id,
            )

        try:
            result = db.transaction(reconcile_work, provider=deps.get_provider())
        except Exception as exc:  # noqa: BLE001 — the next pass converges
            _logger.warning(
                "reconciliation transaction failed; absorbed",
                extra={
                    "planId": plan_id,
                    "orderId": product_order_id,
                    "failure": type(exc).__name__,
                },
            )
            continue
        if result is None:
            continue
        outcome.repairs += result.repairs
        outcome.transitions = _merge_transitions(
            outcome.transitions, result.transitions
        )
        outcome.raised.extend(result.raised)
        outcome.cleared.extend(result.cleared)
        if result.outbox_rows:
            events.publish_rows(result.outbox_rows, provider=deps.get_provider())
        if result.repairs or result.transitions:
            _logger.info(
                "sweeper reconciliation",
                extra={
                    "planId": plan_id,
                    "orderId": product_order_id,
                    "phase": "reconcile",
                    "repairs": result.repairs,
                    "transitions": sum(result.transitions.values()),
                },
            )
    return outcome


def _pass_derive(
    *,
    correlation_id: str,
    now: datetime,
    defaults: SchedulingDefaults,
    risk_fraction: float,
    started_at: float,
) -> _PassOutcome:
    outcome = _PassOutcome()
    for plan_id, product_order_id in _iter_active_plans(started_at):
        if not _within_budget(started_at):
            _logger.warning(
                "sweeper pass budget reached; remaining plans deferred",
                extra={"phase": "derived"},
            )
            break

        def derive_work(
            conn: Executor, *, current_plan_id: str = plan_id
        ) -> _WorkResult | None:
            return _derive_plan(
                conn,
                plan_id=current_plan_id,
                defaults=defaults,
                now=now,
                risk_fraction=risk_fraction,
                correlation_id=correlation_id,
            )

        try:
            result = db.transaction(derive_work, provider=deps.get_provider())
        except Exception as exc:  # noqa: BLE001 — one plan's failure is absorbed
            _logger.warning(
                "derived-date transaction failed; absorbed",
                extra={
                    "planId": plan_id,
                    "orderId": product_order_id,
                    "failure": type(exc).__name__,
                },
            )
            continue
        if result is None:
            continue
        outcome.plans_evaluated += 1
        outcome.transitions = _merge_transitions(
            outcome.transitions, result.transitions
        )
        outcome.raised.extend(result.raised)
        outcome.cleared.extend(result.cleared)
        if result.outbox_rows:
            events.publish_rows(result.outbox_rows, provider=deps.get_provider())
        if result.transitions:
            _logger.info(
                "sweeper derived pass",
                extra={
                    "planId": plan_id,
                    "orderId": product_order_id,
                    "phase": "derived",
                    "transitions": sum(result.transitions.values()),
                },
            )
    return outcome


def _reinvoke_unconfirmed() -> list[str]:
    """Pass 3 — re-invoke the running items with no confirmed execution (the
    D3 safety net). The execution name + the state guard make the re-invoke
    safe; a failure is absorbed (the next pass retries)."""

    def load(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_unconfirmed_running_items(conn)

    items = db.transaction(load, provider=deps.get_provider())
    arn = deps.plan_item_function_arn()
    reinvoke: list[str] = []
    for item in items:
        generation = int(item["execution_generation"])
        attempt = int(item["attempt"])
        execution_name = f"{item['id']}-g{generation}-a{attempt}"
        payload = json.dumps(
            {
                "planItemId": item["id"],
                "executionGeneration": generation,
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
            reinvoke.append(str(item["id"]))
        except Exception as exc:  # noqa: BLE001 — a lost re-invoke is retried
            # by the next pass (the state guard + execution name make it safe).
            _logger.warning(
                "unconfirmed-start re-invoke failed; absorbed (next pass retries)",
                extra={"itemId": item["id"], "failure": type(exc).__name__},
            )
    return reinvoke


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The scheduled reconciliation entry (EventBridge Scheduler, rate 5 min)."""
    correlation_id = new_correlation_id()
    now = _now()
    started_at = time.monotonic()
    with use_correlation(correlation_id):
        defaults = get_scheduling_defaults()
        risk_fraction = _risk_threshold()
        reconciliation = _pass_reconcile(
            correlation_id=correlation_id,
            now=now,
            defaults=defaults,
            risk_fraction=risk_fraction,
            started_at=started_at,
        )
        derived = _pass_derive(
            correlation_id=correlation_id,
            now=now,
            defaults=defaults,
            risk_fraction=risk_fraction,
            started_at=started_at,
        )
        reinvoked = _reinvoke_unconfirmed()
        raised = [*reconciliation.raised, *derived.raised]
        cleared = [*reconciliation.cleared, *derived.cleared]
        transitions = _merge_transitions(
            reconciliation.transitions, derived.transitions
        )
        total_transitions = sum(transitions.values())

        _metrics.add_metric("SweeperPlansEvaluated", "Count", derived.plans_evaluated)
        _metrics.add_metric("SweeperTransitions", "Count", total_transitions)
        for event_type in sorted(transitions):
            _metrics.add_metric(
                f"SweeperTransitions_{event_type}", "Count", transitions[event_type]
            )
        _metrics.add_metric(
            "SweeperReconciliationRepairs", "Count", reconciliation.repairs
        )
        _metrics.add_metric("SweeperReinvokes", "Count", len(reinvoked))

        _logger.info(
            "sweeper pass complete",
            extra={
                "plansEvaluated": derived.plans_evaluated,
                "transitions": total_transitions,
                "repairs": reconciliation.repairs,
                "reinvoked": len(reinvoked),
            },
        )
        return {
            "plansEvaluated": derived.plans_evaluated,
            "raised": raised,
            "cleared": cleared,
            "repairs": reconciliation.repairs,
            "transitions": transitions,
            "reinvoked": reinvoked,
        }
