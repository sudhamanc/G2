"""Sweeper tests (task 6.8, re-pointed for add-four-date-model task 3.9):
the scheduled reconciliation — jeopardy raise / clear keyed to the SLA basis
date and the source model (``stepTimer`` / ``slippage`` / ``hold`` /
``fallout``) — and the unconfirmed-start re-invoke (the D3 safety net)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from galaxy_common import db
from galaxy_common.scheduling_config import (
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from orchestration import deps, repository, sweeper

from .conftest import (
    ITEM_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    seed_plan,
)

CONFIRMED_ARN = (
    "arn:aws:lambda:us-east-2:123456789012:function:"
    "galaxy-dev-orchestration-plan-item:live"
)


class _DefaultsProvider:
    def __init__(self, lead_time_days: int = 14, at_risk_window_days: int = 0) -> None:
        self._defaults = parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": lead_time_days,
                    "atRiskWindowDays": at_risk_window_days,
                }
            )
        )

    def get(self) -> Any:
        return self._defaults


@pytest.fixture(autouse=True)
def _scheduling_defaults() -> Iterator[None]:
    set_scheduling_defaults_reader(_DefaultsProvider(14, 0))
    yield
    reset_scheduling_defaults_reader()


def _freeze(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    monkeypatch.setattr(sweeper, "_now", lambda: instant, raising=False)


def _set_plan_snapshot(
    dsql: Any,
    *,
    acceptance_date: str | None,
    lead_time_days: int | None,
    product_dependencies: list[dict[str, str]] | None,
) -> None:
    plan = next(
        row for row in dsql.tables["orchestration_plan"] if row["id"] == PLAN_ID
    )
    plan["acceptance_date"] = acceptance_date
    plan["lead_time_days"] = lead_time_days
    plan["product_dependencies"] = product_dependencies


def _seed_item_row(
    dsql: Any,
    *,
    item_id: str = ITEM_ID,
    state: str = "running",
    jeopardy: bool = False,
    due_date: datetime | None = None,
    created_at: datetime | None = None,
    execution_arn: str | None = CONFIRMED_ARN,
    execution_generation: int = 1,
    attempt: int = 1,
    requested_date: datetime | None = None,
    committed_date: datetime | None = None,
    forecast_date: datetime | None = None,
    actual_date: datetime | None = None,
    sla_basis_date: datetime | None = None,
    sla_basis_source: str | None = None,
    at_risk: bool = False,
    overdue: bool = False,
    derived_status: str | None = None,
    step_timer_jeopardy: bool = False,
    slippage_jeopardy: bool = False,
    hold_jeopardy: bool = False,
    fallout_jeopardy: bool = False,
    jeopardy_reason: str | None = None,
) -> None:
    dsql.seed(
        "orchestration_plan_item",
        [
            {
                "id": item_id,
                "plan_id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_item_id": "soi-1",
                "pattern_id": "p-1",
                "pattern_version": 1,
                "step_id": "design-connectivity",
                "step_name": None,
                "site_id": None,
                "input_fingerprint": None,
                "depends_on": [],
                "state": state,
                "ponr": False,
                "past_ponr": False,
                "attempt": attempt,
                "execution_generation": execution_generation,
                "started_execution_generation": None,
                "started_attempt": None,
                "execution_arn": execution_arn,
                "execution_name": None,
                "callback_id": None,
                "external_refs": {},
                "jeopardy": jeopardy,
                "jeopardy_raised_at": None,
                "due_date": due_date.isoformat() if due_date else None,
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T08:00:00+00:00",
                "created_at": (created_at or datetime.now(UTC)).isoformat(),
                "updated_at": "2026-12-11T08:00:00+00:00",
                "product_order_item_id": "poi-1",
                "requested_date": requested_date.isoformat()
                if requested_date
                else None,
                "committed_date": committed_date.isoformat()
                if committed_date
                else None,
                "forecast_date": forecast_date.isoformat() if forecast_date else None,
                "actual_date": actual_date.isoformat() if actual_date else None,
                "sla_basis_date": sla_basis_date.isoformat()
                if sla_basis_date
                else None,
                "sla_basis_source": sla_basis_source,
                "at_risk": at_risk,
                "overdue": overdue,
                "derived_status": derived_status,
                "step_timer_jeopardy": step_timer_jeopardy,
                "slippage_jeopardy": slippage_jeopardy,
                "hold_jeopardy": hold_jeopardy,
                "fallout_jeopardy": fallout_jeopardy,
                "jeopardy_reason": jeopardy_reason,
            }
        ],
    )


def _item_row(dsql: Any) -> dict[str, Any]:
    return next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )


def _event_payloads(dsql: Any, event_type: str) -> list[dict[str, Any]]:
    return [
        row["payload"]
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == event_type
    ]


def test_scheduled_check_raises_jeopardy_for_items_without_timers(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "Scheduled check raises jeopardy for items without
    timers", re-pointed: an in-flight item past the risk threshold
    (``sla_basis_date − 20% of the window``) is raised into jeopardy with its
    outbox row; the threshold is keyed to the SLA basis date."""
    now = datetime(2027, 1, 25, 0, 0, 0, tzinfo=UTC)
    _freeze(monkeypatch, now)
    seed_plan(dsql)
    _set_plan_snapshot(
        dsql,
        acceptance_date="2027-01-15T00:00:00+00:00",
        lead_time_days=14,
        product_dependencies=[],
    )
    basis = datetime(2027, 1, 29, tzinfo=UTC)
    _seed_item_row(
        dsql,
        state="running",
        jeopardy=False,
        requested_date=datetime(2027, 3, 31, tzinfo=UTC),
        due_date=datetime(2027, 3, 31, tzinfo=UTC),
        committed_date=None,
        forecast_date=basis,
        sla_basis_date=basis,
        sla_basis_source="leadTimeFallback",
        at_risk=False,
        overdue=False,
        derived_status="onTrack",
        created_at=datetime(2026, 12, 11, 8, 0, 0, tzinfo=UTC),
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["raised"]

    item = _item_row(dsql)
    assert item["jeopardy"] is True
    assert item["step_timer_jeopardy"] is True
    assert item["slippage_jeopardy"] is False
    assert item["jeopardy_reason"] == "sweeper-threshold"
    raised = _event_payloads(dsql, "galaxy.orchestration.PlanJeopardyRaisedEvent")
    assert len(raised) == 1
    assert raised[0]["subject"] == ITEM_ID
    assert raised[0]["orderid"] == PRODUCT_ORDER_ID
    assert raised[0]["correlationid"]
    assert raised[0]["data"]["event"]["planItem"]["reason"] == "sweeper-threshold"


def test_jeopardy_clears_on_recovery_sweeper_leg(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-pointed spec scenario "An Overdue item clears slippage jeopardy": an
    item in jeopardy whose SLA basis date has arrived (overdue is no longer
    "at risk") is cleared once, with its outbox row; At-Risk clears too."""
    _freeze(monkeypatch, datetime(2027, 2, 21, 0, 0, 0, tzinfo=UTC))
    seed_plan(dsql)
    _set_plan_snapshot(
        dsql,
        acceptance_date="2027-02-11T00:00:00+00:00",
        lead_time_days=14,
        product_dependencies=[],
    )
    _seed_item_row(
        dsql,
        state="running",
        jeopardy=True,
        requested_date=datetime(2027, 3, 31, tzinfo=UTC),
        due_date=datetime(2027, 3, 31, tzinfo=UTC),
        committed_date=datetime(2027, 2, 20, tzinfo=UTC),
        forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
        sla_basis_date=datetime(2027, 2, 20, tzinfo=UTC),
        sla_basis_source="committed",
        at_risk=True,
        overdue=False,
        derived_status="atRisk",
        slippage_jeopardy=True,
        jeopardy_reason="forecast-slippage",
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["cleared"]

    item = _item_row(dsql)
    assert item["jeopardy"] is False
    assert item["derived_status"] == "overdue"
    assert item["at_risk"] is False
    cleared = _event_payloads(dsql, "galaxy.orchestration.PlanJeopardyClearedEvent")
    assert len(cleared) == 1
    assert cleared[0]["subject"] == ITEM_ID
    assert cleared[0]["data"]["event"]["planItem"]["reason"] == "overdue-basis-arrived"
    at_risk_cleared = _event_payloads(
        dsql, "galaxy.orchestration.PlanItemAtRiskClearedEvent"
    )
    assert len(at_risk_cleared) == 1
    assert (
        at_risk_cleared[0]["data"]["event"]["planItem"]["reason"]
        == "basis-arrived-overdue"
    )


def test_jeopardy_not_raised_for_item_already_in_jeopardy(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The raise is idempotent: an item already in jeopardy is skipped (no
    second event)."""
    _freeze(monkeypatch, datetime(2027, 1, 25, 0, 0, 0, tzinfo=UTC))
    seed_plan(dsql)
    _set_plan_snapshot(
        dsql,
        acceptance_date="2027-01-15T00:00:00+00:00",
        lead_time_days=14,
        product_dependencies=[],
    )
    basis = datetime(2027, 1, 29, tzinfo=UTC)
    _seed_item_row(
        dsql,
        state="running",
        jeopardy=True,
        requested_date=datetime(2027, 3, 31, tzinfo=UTC),
        due_date=datetime(2027, 3, 31, tzinfo=UTC),
        forecast_date=basis,
        sla_basis_date=basis,
        sla_basis_source="leadTimeFallback",
        at_risk=False,
        overdue=False,
        derived_status="onTrack",
        step_timer_jeopardy=True,
        jeopardy_reason="sweeper-threshold",
        created_at=datetime(2026, 12, 11, 8, 0, 0, tzinfo=UTC),
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID not in result["raised"]
    raised = _event_payloads(dsql, "galaxy.orchestration.PlanJeopardyRaisedEvent")
    assert len(raised) == 0


def test_timer_threshold_is_keyed_to_sla_basis_date_not_requested_date(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivered timer threshold is keyed to ``sla_basis_date`` — a
    requested (``due_date``) date in the past does not raise jeopardy when the
    SLA basis is still in the future."""
    _freeze(monkeypatch, datetime(2027, 1, 12, 0, 0, 0, tzinfo=UTC))
    seed_plan(dsql)
    _set_plan_snapshot(
        dsql,
        acceptance_date="2027-01-10T00:00:00+00:00",
        lead_time_days=14,
        product_dependencies=[],
    )
    basis = datetime(2027, 1, 24, tzinfo=UTC)
    _seed_item_row(
        dsql,
        state="running",
        jeopardy=False,
        requested_date=datetime(2020, 1, 1, tzinfo=UTC),
        due_date=datetime(2020, 1, 1, tzinfo=UTC),
        forecast_date=basis,
        sla_basis_date=basis,
        sla_basis_source="leadTimeFallback",
        at_risk=False,
        overdue=False,
        derived_status="onTrack",
        created_at=datetime(2026, 12, 11, 8, 0, 0, tzinfo=UTC),
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID not in result["raised"]
    assert _event_payloads(dsql, "galaxy.orchestration.PlanJeopardyRaisedEvent") == []
    item = _item_row(dsql)
    assert item["jeopardy"] is False
    assert item["overdue"] is False


def test_unconfirmed_start_is_reinvoked_confirmed_is_not(
    dsql: Any, lambda_client: Any, publisher: Any
) -> None:
    """The unconfirmed-start re-invoke leg: a ``running`` item with no confirmed
    execution (``execution_arn`` null) is re-invoked; a confirmed one (ARN set)
    is not."""
    seed_plan(dsql)
    _seed_item_row(dsql, item_id=ITEM_ID, state="running", execution_arn=None)
    _seed_item_row(
        dsql,
        item_id="confirmed-1",
        state="running",
        execution_arn="arn:aws:lambda:us-east-2:123:function:x:live",
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["reinvoked"]
    assert "confirmed-1" not in result["reinvoked"]

    # The re-invoke used the execution name <planItemId>-g<gen>-a<attempt>.
    invokes = [
        inv
        for inv in lambda_client.invokes
        if inv["DurableExecutionName"] == f"{ITEM_ID}-g1-a1"
    ]
    assert len(invokes) == 1
    assert invokes[0]["InvocationType"] == "Event"


def test_fallout_retry_clears_execution_arn_so_the_sweeper_reconciles(
    dsql: Any, lambda_client: Any, publisher: Any
) -> None:
    """LEG3 regression (the 10.2 deploy-smoke blocker): a fallout item the
    operator retries must be reconcilable by the sweeper's unconfirmed-start
    safety net.

    The retry (``repository.retry_item`` — the operator-retry core) clears the
    execution stamp (``execution_arn``/``execution_name``): the previous
    execution ended when the item fell into fallout, and the retry starts a
    fresh one. The item is then ``running`` with ``execution_arn IS NULL``, so
    the sweeper's unconfirmed-running query selects it and re-invokes it.

    Without the clear, the retried item kept the dead execution's ARN and was
    invisible to that query — and because the router's re-invoke degrades to a
    logged no-op (m-1244: no ``GALAXY_PLAN_ITEM_FUNCTION_ARN`` /
    ``InvokeFunction``), the sweeper is the ONLY reconciliation path, so the
    item bricked in ``running`` and never resumed."""
    seed_plan(dsql)
    _seed_item_row(
        dsql,
        state="fallout",
        execution_arn="arn:aws:lambda:us-east-2:123:function:stale:live",
        execution_generation=1,
        attempt=2,
    )
    # The operator retry: fallout → running, new attempt, execution stamp cleared.
    retried = db.transaction(
        lambda conn: repository.retry_item(conn, ITEM_ID, attempt=3),
        provider=deps.get_provider(),
    )
    assert retried is True
    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["state"] == "running"
    assert item["attempt"] == 3
    # The execution stamp is cleared — the item is now an unconfirmed start.
    assert item["execution_arn"] is None
    assert item["execution_name"] is None
    # The sweeper's unconfirmed-start safety net re-invokes the retried item.
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["reinvoked"]
