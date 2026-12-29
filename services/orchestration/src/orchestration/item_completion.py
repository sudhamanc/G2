"""The four-date facts a completed plan item records, shared by both completion paths.

An automated item completes in the plan-item execution's ``complete-item``
step; a manual capability item completes in the manual-task completion
command. Both record the same dates and clear the same flags in their own
transaction, so the rule lives here once (add-four-date-model, task 3.8).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from galaxy_common.scheduling import sla_basis
from galaxy_common.scheduling_config import SHIPPED_DEFAULT_LEAD_TIME_DAYS
from orchestration import repository

__all__ = ["CompletionFacts", "record_completion"]


@dataclass(frozen=True)
class CompletionFacts:
    """What the completion cleared, for the caller's events and audit."""

    was_at_risk: bool
    was_in_jeopardy: bool
    #: Why the jeopardy flag cleared (meaningful when ``was_in_jeopardy``).
    jeopardy_clear_reason: str


def _parse_iso(value: Any) -> datetime | None:
    """A ``timestamptz`` value (``datetime`` or ISO text) as an aware UTC time."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _completion_sla_basis(
    conn: Any, item: dict[str, Any]
) -> tuple[datetime | None, str | None]:
    """The SLA basis date and source for a completion (add-four-date-model,
    task 3.8 / design › Workflows, complete-item): the stored basis when
    present, else recomputed with the shared rules (ADR-0040) from the item's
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


def record_completion(
    conn: Any, before: dict[str, Any], *, now: datetime
) -> CompletionFacts:
    """Record ``actual_date = forecast_date = now`` and the SLA basis
    (recomputed only when null), set ``derived_status = 'complete'`` and clear
    the At-Risk, Overdue and jeopardy flags. ``before`` is the item as it was
    before the completion; the caller owns the state transition, the events
    and the transaction."""
    item_id = str(before["id"])
    basis_date, basis_source = _completion_sla_basis(conn, before)
    repository.update_item_four_dates(
        conn,
        item_id,
        requested_date=_parse_iso(before.get("requested_date"))
        or _parse_iso(before.get("due_date")),
        committed_date=_parse_iso(before.get("committed_date")),
        forecast_date=now,
        actual_date=now,
        sla_basis_date=basis_date,
        sla_basis_source=basis_source,
    )
    repository.update_item_derived_status(
        conn, item_id, at_risk=False, overdue=False, derived_status="complete"
    )
    # ADR-0043: completion excludes every jeopardy source; clear the four
    # persisted sources and the effective flag.
    repository.update_item_jeopardy_sources(
        conn,
        item_id,
        step_timer_jeopardy=False,
        slippage_jeopardy=False,
        hold_jeopardy=False,
        fallout_jeopardy=False,
        jeopardy_reason=None,
    )
    was_in_jeopardy = bool(before.get("jeopardy") or False)
    if was_in_jeopardy:
        repository.set_item_jeopardy(conn, item_id, jeopardy=False, raised_at=None)
    return CompletionFacts(
        was_at_risk=bool(before.get("at_risk") or False),
        was_in_jeopardy=was_in_jeopardy,
        jeopardy_clear_reason=(
            "completed-within-due-date"
            if basis_date is None or now <= basis_date
            else "completed"
        ),
    )
