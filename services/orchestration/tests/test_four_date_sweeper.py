"""Four-date sweeper tests (add-four-date-model, task 3.9).

The reworked 5-minute sweeper runs three passes over the active/hold plans:
(1) reconciliation and lazy backfill from the product order (one M2M read per
plan, keyset-paginated page 50), (2) the derived-date and jeopardy diff pass
using ``galaxy_common.scheduling`` and the live at-risk window, keyed to
``sla_basis_date``, and (3) the delivered unconfirmed-start re-invoke.

Every test freezes the sweeper clock (``sweeper._now``) and injects the
scheduling defaults provider; no sleeps and no AWS calls.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from galaxy_common import scheduling_config
from galaxy_common.scheduling_config import (
    SchedulingDefaultsReader,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from orchestration import sweeper

from . import fakedb
from .conftest import (
    ITEM_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
)

SERVICE_ORDER_ITEM_ID = "soi-1"
PATTERN_ID = "p-1"
AUDIT_TABLE = "orchestration_audit_record"
OUTBOX_TABLE = "orchestration_outbox"
CONFIRMED_ARN = (
    "arn:aws:lambda:us-east-2:123456789012:function:"
    "galaxy-dev-orchestration-plan-item:live"
)


class _DefaultsProvider:
    """A fixed scheduling-defaults provider (the reader protocol)."""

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


class _RecordingMetrics:
    """Records ``add_metric`` calls (Powertools Metrics stand-in)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.calls.append((name, unit, value))

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.calls if metric == name)


class _LogCapture(logging.Handler):
    """Captures log records emitted through the Powertools logger handler."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture(autouse=True)
def _scheduling_defaults() -> Iterator[None]:
    set_scheduling_defaults_reader(_DefaultsProvider(14, 0))
    yield
    reset_scheduling_defaults_reader()


@pytest.fixture(autouse=True)
def _clean_order_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRODUCT_ORDERING_BASE_URL", raising=False)
    monkeypatch.delenv("GALAXY_PRODUCT_ORDERING_API_URL", raising=False)


@pytest.fixture
def log_capture() -> Iterator[_LogCapture]:
    capture = _LogCapture()
    sweeper._logger.addHandler(capture)
    yield capture
    sweeper._logger.removeHandler(capture)


def _freeze(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    monkeypatch.setattr(sweeper, "_now", lambda: instant, raising=False)


def _plan_row(
    *,
    plan_id: str = PLAN_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    state: str = "active",
    acceptance_date: str | None = None,
    lead_time_days: int | None = None,
    product_dependencies: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "id": plan_id,
        "service_order_id": service_order_id,
        "product_order_id": product_order_id,
        "state": state,
        "generation": 1,
        "jeopardy": False,
        "hold_reason": None,
        "cancellation_ref": None,
        "last_applied_revision_ref": None,
        "created_at": "2026-12-11T08:00:00+00:00",
        "updated_at": "2026-12-11T08:00:00+00:00",
        "acceptance_date": acceptance_date,
        "lead_time_days": lead_time_days,
        "product_dependencies": product_dependencies,
    }


def _item_row(
    *,
    item_id: str = ITEM_ID,
    plan_id: str = PLAN_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    service_order_item_id: str = SERVICE_ORDER_ITEM_ID,
    product_order_item_id: str | None = "poi-1",
    state: str = "running",
    requested_date: str | None = None,
    due_date: str | None = None,
    committed_date: str | None = None,
    forecast_date: str | None = None,
    actual_date: str | None = None,
    sla_basis_date: str | None = None,
    sla_basis_source: str | None = None,
    at_risk: bool = False,
    overdue: bool = False,
    derived_status: str | None = None,
    jeopardy: bool = False,
    step_timer_jeopardy: bool = False,
    slippage_jeopardy: bool = False,
    hold_jeopardy: bool = False,
    fallout_jeopardy: bool = False,
    jeopardy_reason: str | None = None,
    created_at: str = "2026-12-11T08:00:00+00:00",
    execution_arn: str | None = CONFIRMED_ARN,
    execution_name: str | None = "exec-1",
) -> dict[str, Any]:
    return {
        "id": item_id,
        "plan_id": plan_id,
        "service_order_id": service_order_id,
        "product_order_id": product_order_id,
        "service_order_item_id": service_order_item_id,
        "pattern_id": PATTERN_ID,
        "pattern_version": 1,
        "step_id": "design-connectivity",
        "step_name": None,
        "site_id": None,
        "input_fingerprint": None,
        "depends_on": [],
        "state": state,
        "ponr": False,
        "past_ponr": False,
        "attempt": 1,
        "execution_generation": 1,
        "started_execution_generation": 1,
        "started_attempt": 1,
        "execution_arn": execution_arn,
        "execution_name": execution_name,
        "callback_id": None,
        "external_refs": {},
        "jeopardy": jeopardy,
        "jeopardy_raised_at": None,
        "due_date": due_date,
        "resume_state": None,
        "last_error": None,
        "state_changed_at": "2026-12-11T08:00:00+00:00",
        "created_at": created_at,
        "updated_at": "2026-12-11T08:00:00+00:00",
        "input_values": None,
        "product_order_item_id": product_order_item_id,
        "requested_date": requested_date,
        "committed_date": committed_date,
        "forecast_date": forecast_date,
        "actual_date": actual_date,
        "sla_basis_date": sla_basis_date,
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


def _seed_plan(dsql: Any, row: dict[str, Any]) -> None:
    dsql.seed("orchestration_plan", [row])


def _seed_item(dsql: Any, row: dict[str, Any]) -> None:
    dsql.seed("orchestration_plan_item", [row])


def _row(dsql: Any, table: str, row_id: str) -> dict[str, Any]:
    return next(row for row in dsql.tables[table] if str(row.get("id")) == str(row_id))


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _outbox_payloads(dsql: Any) -> list[dict[str, Any]]:
    return [row["payload"] for row in dsql.tables.get(OUTBOX_TABLE, [])]


def _product_order(
    *,
    product_order_id: str = PRODUCT_ORDER_ID,
    creation_date: str = "2027-01-15T00:00:00+00:00",
    requested_completion: str = "2027-03-31T00:00:00+00:00",
    expected_completion: str | None = None,
    item_ids: tuple[str, ...] = ("poi-1",),
) -> dict[str, Any]:
    order: dict[str, Any] = {
        "id": product_order_id,
        "creationDate": creation_date,
        "requestedCompletionDate": requested_completion,
        "productOrderItem": [
            {"id": item_id, "productOrderItemRelationship": []} for item_id in item_ids
        ],
    }
    if expected_completion is not None:
        order["expectedCompletionDate"] = expected_completion
    return order


# ==========================================================================
# Pass 2 — derived-date and jeopardy diff (the 2027-02-20 / 2027-02-21
# boundary scenario)
# ==========================================================================


def test_overdue_at_basis_arrival_clears_at_risk_and_jeopardy_once(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify condition: at 2027-02-21T00:00:00Z an incomplete item with SLA
    basis 2027-02-20 transitions to overdue with exactly one at-risk-clear and
    one jeopardy-clear event; the repeated sweep publishes nothing further."""
    _freeze(monkeypatch, datetime(2027, 2, 21, 0, 0, 0, tzinfo=UTC))
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-02-11T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date="2027-02-20T00:00:00+00:00",
            forecast_date="2027-02-25T00:00:00+00:00",
            sla_basis_date="2027-02-20T00:00:00+00:00",
            sla_basis_source="committed",
            at_risk=True,
            overdue=False,
            derived_status="atRisk",
            jeopardy=True,
            slippage_jeopardy=True,
            jeopardy_reason="forecast-slippage",
        ),
    )
    result = sweeper.handler({}, None)

    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert item["overdue"] is True
    assert item["at_risk"] is False
    assert item["derived_status"] == "overdue"
    assert item["jeopardy"] is False
    assert item["slippage_jeopardy"] is False
    assert item["jeopardy_reason"] is None

    payloads = _outbox_payloads(dsql)
    assert [payload["type"] for payload in payloads] == [
        "galaxy.orchestration.PlanItemAtRiskClearedEvent",
        "galaxy.orchestration.PlanJeopardyClearedEvent",
    ]
    for payload in payloads:
        assert payload["subject"] == ITEM_ID
        assert payload["orderid"] == PRODUCT_ORDER_ID
        assert payload["correlationid"]
    at_risk_body = payloads[0]["data"]["event"]["planItem"]
    assert at_risk_body["reason"] == "basis-arrived-overdue"
    assert at_risk_body["atRisk"] is False
    assert at_risk_body["derivedStatus"] == "overdue"
    assert at_risk_body["slaBasisDate"].startswith("2027-02-20")
    jeopardy_body = payloads[1]["data"]["event"]["planItem"]
    assert jeopardy_body["reason"] == "overdue-basis-arrived"
    assert jeopardy_body["jeopardy"] is False
    assert jeopardy_body["slaBasisDate"].startswith("2027-02-20")

    assert ITEM_ID in result["cleared"]
    assert result["raised"] == []

    audits = [
        entry
        for entry in dsql.tables.get(AUDIT_TABLE, [])
        if entry["action"] == "jeopardyCleared"
    ]
    assert len(audits) == 1
    assert audits[0]["actor_type"] == "system"
    assert audits[0]["actor_id"] == "orchestration"
    assert audits[0]["context"]["reason"] == "overdue-basis-arrived"
    assert audits[0]["correlation_id"] == payloads[1]["correlationid"]

    # Pure diff: a repeated sweep finds no change and publishes nothing more.
    sweeper.handler({}, None)
    assert len(_outbox_payloads(dsql)) == 2


def test_slippage_raises_at_risk_and_jeopardy_once(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forecast past the basis while not overdue raises At-Risk (reason
    ``forecast-past-basis``) and slippage jeopardy (reason
    ``forecast-slippage``) exactly once."""
    _freeze(monkeypatch, datetime(2027, 2, 18, 0, 0, 0, tzinfo=UTC))
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-02-11T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date="2027-02-20T00:00:00+00:00",
            forecast_date="2027-02-25T00:00:00+00:00",
            sla_basis_date="2027-02-20T00:00:00+00:00",
            sla_basis_source="committed",
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
            jeopardy=False,
            created_at="2027-02-18T00:00:00+00:00",
        ),
    )
    result = sweeper.handler({}, None)

    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert item["at_risk"] is True
    assert item["derived_status"] == "atRisk"
    assert item["overdue"] is False
    assert item["jeopardy"] is True
    assert item["slippage_jeopardy"] is True
    assert item["step_timer_jeopardy"] is False
    assert item["jeopardy_reason"] == "forecast-slippage"

    payloads = _outbox_payloads(dsql)
    assert [payload["type"] for payload in payloads] == [
        "galaxy.orchestration.PlanItemAtRiskRaisedEvent",
        "galaxy.orchestration.PlanJeopardyRaisedEvent",
    ]
    assert payloads[0]["data"]["event"]["planItem"]["reason"] == "forecast-past-basis"
    assert payloads[1]["data"]["event"]["planItem"]["reason"] == "forecast-slippage"
    assert ITEM_ID in result["raised"]

    audits = [
        entry
        for entry in dsql.tables.get(AUDIT_TABLE, [])
        if entry["action"] == "jeopardyRaised"
    ]
    assert len(audits) == 1
    assert audits[0]["context"]["reason"] == "forecast-slippage"
    assert "riskThreshold" in audits[0]["context"]

    sweeper.handler({}, None)
    assert len(_outbox_payloads(dsql)) == 2


def test_configured_at_risk_window_marks_forecast_within_window_and_reset_clears(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live at-risk window: a 10-day window marks a forecast inside the
    window At-Risk (reason ``forecast-within-window``); resetting to 0 clears
    it (reason ``window-reconfigured``)."""
    _freeze(monkeypatch, datetime(2027, 2, 18, 0, 0, 0, tzinfo=UTC))
    set_scheduling_defaults_reader(_DefaultsProvider(14, 10))
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-02-04T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date="2027-02-20T00:00:00+00:00",
            forecast_date="2027-02-18T00:00:00+00:00",
            sla_basis_date="2027-02-20T00:00:00+00:00",
            sla_basis_source="committed",
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
            jeopardy=False,
            created_at="2027-02-17T00:00:00+00:00",
        ),
    )
    sweeper.handler({}, None)

    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert item["at_risk"] is True
    assert item["derived_status"] == "atRisk"
    assert item["jeopardy"] is False
    payloads = _outbox_payloads(dsql)
    assert [payload["type"] for payload in payloads] == [
        "galaxy.orchestration.PlanItemAtRiskRaisedEvent"
    ]
    assert (
        payloads[0]["data"]["event"]["planItem"]["reason"] == "forecast-within-window"
    )

    # Reset the window to 0 (disabled): the next evaluation clears At-Risk.
    set_scheduling_defaults_reader(_DefaultsProvider(14, 0))
    sweeper.handler({}, None)
    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert item["at_risk"] is False
    assert item["derived_status"] == "onTrack"
    payloads = _outbox_payloads(dsql)
    assert [payload["type"] for payload in payloads] == [
        "galaxy.orchestration.PlanItemAtRiskRaisedEvent",
        "galaxy.orchestration.PlanItemAtRiskClearedEvent",
    ]
    assert payloads[1]["data"]["event"]["planItem"]["reason"] == "window-reconfigured"


# ==========================================================================
# Pass 1 — reconciliation and lazy backfill
# ==========================================================================


def test_legacy_null_snapshot_is_backfilled_from_order_creation_date(
    dsql: Any, product_ordering: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify condition: a legacy row with NULL snapshot is backfilled from
    the order's ``creationDate`` (acceptance date, default lead time snapshot,
    dependency edges); forecast and SLA basis are derived from the snapshot."""
    _freeze(monkeypatch, datetime(2027, 1, 16, 0, 0, 0, tzinfo=UTC))
    metrics = _RecordingMetrics()
    monkeypatch.setattr(sweeper, "_metrics", metrics, raising=False)
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date=None,
            lead_time_days=None,
            product_dependencies=None,
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            due_date="2027-03-31T00:00:00+00:00",
            requested_date=None,
            committed_date=None,
            forecast_date=None,
            sla_basis_date=None,
            sla_basis_source=None,
            derived_status=None,
        ),
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        creation_date="2027-01-15T10:30:00+00:00",
        requested_completion="2027-03-31T00:00:00+00:00",
    )

    result = sweeper.handler({}, None)

    plan = _row(dsql, "orchestration_plan", PLAN_ID)
    assert _dt(plan["acceptance_date"]) == datetime(2027, 1, 15, 10, 30, tzinfo=UTC)
    assert plan["lead_time_days"] == 14
    assert _decode(plan["product_dependencies"]) == []

    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert _dt(item["forecast_date"]) == datetime(2027, 1, 29, tzinfo=UTC)
    assert _dt(item["sla_basis_date"]) == datetime(2027, 1, 29, tzinfo=UTC)
    assert item["sla_basis_source"] == "leadTimeFallback"
    assert item["derived_status"] == "onTrack"
    assert item["at_risk"] is False
    assert item["overdue"] is False

    payloads = _outbox_payloads(dsql)
    date_events = [
        payload
        for payload in payloads
        if payload["type"] == "galaxy.orchestration.PlanItemDateChangeEvent"
    ]
    assert len(date_events) == 1
    body = date_events[0]["data"]["event"]["planItem"]
    assert body["requestedDate"].startswith("2027-03-31")
    assert body["committedDate"] is None
    assert body["forecastDate"].startswith("2027-01-29")
    assert body["slaBasisDate"].startswith("2027-01-29")
    assert body["slaBasisSource"] == "leadTimeFallback"
    assert body["derivedStatus"] == "onTrack"
    assert date_events[0]["subject"] == ITEM_ID
    assert date_events[0]["orderid"] == PRODUCT_ORDER_ID
    assert date_events[0]["correlationid"]

    assert metrics.count("SweeperReconciliationRepairs") >= 1
    assert result["repairs"] >= 1


def test_legacy_backfill_snapshots_product_dependencies_and_recomputes_forecast(
    dsql: Any, product_ordering: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy snapshot backfill also captures the order's dependency edges
    and recomputes the dependent product's forecast (acceptance 2027-01-15,
    14-day lead time: A 2027-01-29, B relying on A 2027-02-12)."""
    _freeze(monkeypatch, datetime(2027, 1, 16, 0, 0, 0, tzinfo=UTC))
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date=None,
            lead_time_days=None,
            product_dependencies=None,
        ),
    )
    item_a = "00000000-0000-4000-8000-000000000a01"
    item_b = "00000000-0000-4000-8000-000000000b01"
    _seed_item(
        dsql,
        _item_row(
            item_id=item_a,
            service_order_item_id="soi-a",
            product_order_item_id="poi-a",
            due_date="2027-03-31T00:00:00+00:00",
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            item_id=item_b,
            service_order_item_id="soi-b",
            product_order_item_id="poi-b",
            due_date="2027-03-31T00:00:00+00:00",
        ),
    )
    order = _product_order(
        creation_date="2027-01-15T00:00:00+00:00",
        requested_completion="2027-03-31T00:00:00+00:00",
        item_ids=("poi-a", "poi-b"),
    )
    order["productOrderItem"][1]["productOrderItemRelationship"] = [
        {"id": "poi-a", "relationshipType": "reliesOn"}
    ]
    product_ordering.orders[PRODUCT_ORDER_ID] = order

    result = sweeper.handler({}, None)

    plan = _row(dsql, "orchestration_plan", PLAN_ID)
    assert _decode(plan["product_dependencies"]) == [
        {
            "itemId": "poi-b",
            "dependsOnItemId": "poi-a",
            "relationshipType": "reliesOn",
        }
    ]
    row_a = _row(dsql, "orchestration_plan_item", item_a)
    row_b = _row(dsql, "orchestration_plan_item", item_b)
    assert _dt(row_a["forecast_date"]) == datetime(2027, 1, 29, tzinfo=UTC)
    assert _dt(row_b["forecast_date"]) == datetime(2027, 2, 12, tzinfo=UTC)
    assert row_a["derived_status"] == "onTrack"
    assert row_b["at_risk"] is True
    assert row_b["derived_status"] == "atRisk"
    assert row_b["jeopardy"] is True
    assert row_b["slippage_jeopardy"] is True
    assert item_b in result["raised"]
    payloads = _outbox_payloads(dsql)
    types = [payload["type"] for payload in payloads]
    assert types.count("galaxy.orchestration.PlanItemDateChangeEvent") == 2
    assert types.count("galaxy.orchestration.PlanItemAtRiskRaisedEvent") == 1
    assert types.count("galaxy.orchestration.PlanJeopardyRaisedEvent") == 1


def test_extending_committed_date_clears_at_risk_and_slippage_jeopardy(
    dsql: Any, product_ordering: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconciliation repairs an extended committed date: the committed/basis
    columns update, At-Risk clears (reason ``committed-date-extended``) and
    slippage jeopardy clears (reason ``recovered``) — one event each."""
    _freeze(monkeypatch, datetime(2027, 2, 18, 0, 0, 0, tzinfo=UTC))
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-02-11T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date="2027-02-20T00:00:00+00:00",
            forecast_date="2027-02-25T00:00:00+00:00",
            sla_basis_date="2027-02-20T00:00:00+00:00",
            sla_basis_source="committed",
            at_risk=True,
            overdue=False,
            derived_status="atRisk",
            jeopardy=True,
            slippage_jeopardy=True,
            jeopardy_reason="forecast-slippage",
            created_at="2027-02-18T00:00:00+00:00",
        ),
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        creation_date="2027-02-11T00:00:00+00:00",
        requested_completion="2027-03-31T00:00:00+00:00",
        expected_completion="2027-03-10T00:00:00+00:00",
    )

    result = sweeper.handler({}, None)

    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert _dt(item["committed_date"]) == datetime(2027, 3, 10, tzinfo=UTC)
    assert _dt(item["sla_basis_date"]) == datetime(2027, 3, 10, tzinfo=UTC)
    assert item["at_risk"] is False
    assert item["derived_status"] == "onTrack"
    assert item["jeopardy"] is False
    assert item["slippage_jeopardy"] is False

    payloads = _outbox_payloads(dsql)
    assert [payload["type"] for payload in payloads] == [
        "galaxy.orchestration.PlanItemDateChangeEvent",
        "galaxy.orchestration.PlanItemAtRiskClearedEvent",
        "galaxy.orchestration.PlanJeopardyClearedEvent",
    ]
    assert (
        payloads[1]["data"]["event"]["planItem"]["reason"] == "committed-date-extended"
    )
    assert payloads[2]["data"]["event"]["planItem"]["reason"] == "recovered"
    assert ITEM_ID in result["cleared"]
    assert result["repairs"] >= 1


def test_missed_date_change_is_repaired_by_reconciliation_and_emits_once(
    dsql: Any, product_ordering: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify condition: a missed date change is repaired by reconciliation
    (committed date + SLA basis) and emits exactly one date-change event; a
    repeated sweep publishes nothing further."""
    _freeze(monkeypatch, datetime(2027, 1, 16, 0, 0, 0, tzinfo=UTC))
    metrics = _RecordingMetrics()
    monkeypatch.setattr(sweeper, "_metrics", metrics, raising=False)
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-01-15T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date=None,
            forecast_date="2027-01-29T00:00:00+00:00",
            sla_basis_date="2027-01-29T00:00:00+00:00",
            sla_basis_source="leadTimeFallback",
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
        ),
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        creation_date="2027-01-15T00:00:00+00:00",
        requested_completion="2027-03-31T00:00:00+00:00",
        expected_completion="2027-02-20T00:00:00+00:00",
    )

    result = sweeper.handler({}, None)

    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert _dt(item["committed_date"]) == datetime(2027, 2, 20, tzinfo=UTC)
    assert _dt(item["sla_basis_date"]) == datetime(2027, 2, 20, tzinfo=UTC)
    assert item["sla_basis_source"] == "committed"
    assert item["derived_status"] == "onTrack"

    payloads = _outbox_payloads(dsql)
    assert [payload["type"] for payload in payloads] == [
        "galaxy.orchestration.PlanItemDateChangeEvent"
    ]
    body = payloads[0]["data"]["event"]["planItem"]
    assert body["requestedDate"].startswith("2027-03-31")
    assert body["committedDate"].startswith("2027-02-20")
    assert body["forecastDate"].startswith("2027-01-29")
    assert body["slaBasisDate"].startswith("2027-02-20")
    assert body["slaBasisSource"] == "committed"
    assert body["derivedStatus"] == "onTrack"
    assert payloads[0]["subject"] == ITEM_ID
    assert payloads[0]["orderid"] == PRODUCT_ORDER_ID
    assert payloads[0]["correlationid"]

    assert result["repairs"] >= 1
    assert metrics.count("SweeperReconciliationRepairs") >= 1

    sweeper.handler({}, None)
    assert len(_outbox_payloads(dsql)) == 1


def test_reconciliation_read_failure_is_absorbed_and_derived_pass_still_runs(
    dsql: Any,
    product_ordering: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
    log_capture: _LogCapture,
) -> None:
    """A product-order read failure for one plan is logged and absorbed; the
    derived pass still evaluates the plan and transitions its overdue item."""
    _freeze(monkeypatch, datetime(2027, 2, 21, 0, 0, 0, tzinfo=UTC))
    product_ordering.orders = {}
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-02-11T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date="2027-02-20T00:00:00+00:00",
            forecast_date="2027-02-25T00:00:00+00:00",
            sla_basis_date="2027-02-20T00:00:00+00:00",
            sla_basis_source="committed",
            at_risk=True,
            overdue=False,
            derived_status="atRisk",
            jeopardy=True,
            slippage_jeopardy=True,
            jeopardy_reason="forecast-slippage",
        ),
    )
    result = sweeper.handler({}, None)

    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert item["overdue"] is True
    assert item["derived_status"] == "overdue"
    assert [payload["type"] for payload in _outbox_payloads(dsql)] == [
        "galaxy.orchestration.PlanItemAtRiskClearedEvent",
        "galaxy.orchestration.PlanJeopardyClearedEvent",
    ]
    assert ITEM_ID in result["cleared"]

    failures = [
        record
        for record in log_capture.records
        if getattr(record, "planId", None) == PLAN_ID
        and getattr(record, "failure", None) == "TmfApiError"
    ]
    assert failures
    assert getattr(failures[0], "orderId", None) == PRODUCT_ORDER_ID


# ==========================================================================
# Configuration fallback (invalid or missing SSM parameter)
# ==========================================================================


@pytest.mark.parametrize("mode", ["missing", "invalid"])
def test_invalid_or_missing_scheduling_parameter_uses_shipped_defaults(
    dsql: Any,
    product_ordering: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Verify condition: an invalid or missing SSM parameter evaluates with
    the shipped (14, 0) defaults and increments SchedulingConfigFallbacks."""
    _freeze(monkeypatch, datetime(2027, 1, 16, 0, 0, 0, tzinfo=UTC))

    class _FakeSsm:
        def get_parameter(self, *, Name: str) -> dict[str, Any]:
            if mode == "missing":
                raise RuntimeError(f"ParameterNotFound: {Name}")
            return {
                "Parameter": {
                    "Value": json.dumps(
                        {"defaultLeadTimeDays": 0, "atRiskWindowDays": 500}
                    )
                }
            }

    config_metrics = _RecordingMetrics()
    monkeypatch.setattr(scheduling_config, "_metrics", config_metrics)
    reset_scheduling_defaults_reader()
    set_scheduling_defaults_reader(
        SchedulingDefaultsReader(
            ssm=_FakeSsm(),
            parameter_name="/galaxy/test/platform/scheduling-defaults",
            ttl_seconds=30,
        )
    )
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-01-15T00:00:00+00:00",
            lead_time_days=None,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            due_date="2027-03-31T00:00:00+00:00",
            forecast_date=None,
            sla_basis_date=None,
            sla_basis_source=None,
            derived_status=None,
        ),
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        creation_date="2027-01-15T00:00:00+00:00",
        requested_completion="2027-03-31T00:00:00+00:00",
    )

    sweeper.handler({}, None)

    plan = _row(dsql, "orchestration_plan", PLAN_ID)
    assert plan["lead_time_days"] == 14
    item = _row(dsql, "orchestration_plan_item", ITEM_ID)
    assert _dt(item["sla_basis_date"]) == datetime(2027, 1, 29, tzinfo=UTC)
    assert item["sla_basis_source"] == "leadTimeFallback"
    assert item["at_risk"] is False
    assert item["derived_status"] == "onTrack"
    assert config_metrics.count("SchedulingConfigFallbacks") == 1


# ==========================================================================
# Metrics, logs and correlation
# ==========================================================================


def test_metrics_and_logs_carry_identifiers_and_correlation_only(
    dsql: Any,
    product_ordering: Any,
    publisher: Any,
    lambda_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    log_capture: _LogCapture,
) -> None:
    """Metrics report plans evaluated, transitions (total and per event type),
    reconciliation repairs and re-invokes; logs carry identifiers, counts and
    the correlation id only (no payload bodies or secrets)."""
    _freeze(monkeypatch, datetime(2027, 1, 16, 0, 0, 0, tzinfo=UTC))
    metrics = _RecordingMetrics()
    monkeypatch.setattr(sweeper, "_metrics", metrics, raising=False)
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-01-15T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date=None,
            forecast_date="2027-01-29T00:00:00+00:00",
            sla_basis_date="2027-01-29T00:00:00+00:00",
            sla_basis_source="leadTimeFallback",
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            item_id="11111111-0000-4000-8000-000000000002",
            service_order_item_id="soi-2",
            product_order_item_id="poi-2",
            execution_arn=None,
            execution_name=None,
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date="2027-02-20T00:00:00+00:00",
            forecast_date="2027-01-29T00:00:00+00:00",
            sla_basis_date="2027-02-20T00:00:00+00:00",
            sla_basis_source="committed",
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
        ),
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        creation_date="2027-01-15T00:00:00+00:00",
        requested_completion="2027-03-31T00:00:00+00:00",
        expected_completion="2027-02-20T00:00:00+00:00",
        item_ids=("poi-1", "poi-2"),
    )

    sweeper.handler({}, None)

    assert metrics.count("SweeperPlansEvaluated") == 1
    assert metrics.count("SweeperTransitions") == 1
    assert metrics.count("SweeperTransitions_PlanItemDateChangeEvent") == 1
    assert metrics.count("SweeperReconciliationRepairs") >= 1
    assert metrics.count("SweeperReinvokes") == 1

    payloads = _outbox_payloads(dsql)
    assert len(payloads) == 1
    correlation_id = payloads[0]["correlationid"]
    assert log_capture.records
    assert all(
        getattr(record, "correlation_id", None) == correlation_id
        for record in log_capture.records
    )
    plan_records = [
        record
        for record in log_capture.records
        if getattr(record, "planId", None) == PLAN_ID
    ]
    assert plan_records
    for record in log_capture.records:
        assert not hasattr(record, "payload")
        assert not hasattr(record, "envelope")
        assert not hasattr(record, "event")
        assert "planItem" not in record.getMessage()
        assert "expectedCompletionDate" not in record.getMessage()
        assert "2027-02-20" not in record.getMessage()


# ==========================================================================
# Keyset pagination over active/hold plans (page 50; small page in the test)
# ==========================================================================


def test_keyset_pagination_evaluates_every_active_and_hold_plan(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active and hold plans are swept across keyset pages; the hold plan's
    items keep the hold jeopardy source while overdue clears At-Risk."""
    _freeze(monkeypatch, datetime(2027, 2, 21, 0, 0, 0, tzinfo=UTC))
    monkeypatch.setattr(sweeper, "PAGE_SIZE", 2, raising=False)
    original_compare = fakedb._compare

    def _text_compare(row_value: Any, op: str, param: Any) -> bool:
        if (
            isinstance(row_value, str)
            and isinstance(param, str)
            and op in (">", "<", ">=", "<=", "<>")
        ):
            if op == ">":
                return row_value > param
            if op == "<":
                return row_value < param
            if op == ">=":
                return row_value >= param
            if op == "<=":
                return row_value <= param
            return row_value != param
        return original_compare(row_value, op, param)

    monkeypatch.setattr(fakedb, "_compare", _text_compare)

    metrics = _RecordingMetrics()
    monkeypatch.setattr(sweeper, "_metrics", metrics, raising=False)
    plans = [
        ("00000000-0000-4000-8000-000000000001", "active"),
        ("00000000-0000-4000-8000-000000000002", "hold"),
        ("00000000-0000-4000-8000-000000000003", "active"),
    ]
    for index, (plan_id, state) in enumerate(plans, start=1):
        item_id = f"00000000-0000-4000-8000-00000000010{index}"
        _seed_plan(
            dsql,
            _plan_row(
                plan_id=plan_id,
                service_order_id=f"so-{index}",
                product_order_id=f"po-{index}",
                state=state,
                acceptance_date="2027-02-11T00:00:00+00:00",
                lead_time_days=14,
                product_dependencies=[],
            ),
        )
        _seed_item(
            dsql,
            _item_row(
                item_id=item_id,
                plan_id=plan_id,
                service_order_id=f"so-{index}",
                product_order_id=f"po-{index}",
                service_order_item_id=f"soi-{index}",
                product_order_item_id=f"poi-{index}",
                requested_date="2027-03-31T00:00:00+00:00",
                due_date="2027-03-31T00:00:00+00:00",
                committed_date="2027-02-20T00:00:00+00:00",
                forecast_date="2027-02-25T00:00:00+00:00",
                sla_basis_date="2027-02-20T00:00:00+00:00",
                sla_basis_source="committed",
                at_risk=True,
                overdue=False,
                derived_status="atRisk",
                jeopardy=True,
                slippage_jeopardy=True,
                jeopardy_reason="forecast-slippage",
            ),
        )

    result = sweeper.handler({}, None)

    assert result["plansEvaluated"] == 3
    assert metrics.count("SweeperPlansEvaluated") == 3
    for index, (plan_id, state) in enumerate(plans, start=1):
        item_id = f"00000000-0000-4000-8000-00000000010{index}"
        item = _row(dsql, "orchestration_plan_item", item_id)
        assert item["derived_status"] == "overdue"
        assert item["overdue"] is True
        assert item["at_risk"] is False
        if state == "hold":
            assert item["hold_jeopardy"] is True
            assert item["jeopardy"] is True
        else:
            assert item["jeopardy"] is False
            assert item_id in result["cleared"]


# ==========================================================================
# Board m-3347 — the sweeper reads PRODUCT_ORDERING_BASE_URL
# ==========================================================================


def test_reconciliation_client_reads_product_ordering_base_url(
    dsql: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweeper builds its product-order read client from its own
    ``PRODUCT_ORDERING_BASE_URL`` env (design › Configuration, board m-3347),
    not the coordinator's ``GALAXY_PRODUCT_ORDERING_API_URL``."""
    _freeze(monkeypatch, datetime(2027, 1, 16, 0, 0, 0, tzinfo=UTC))
    base_url = "https://po.example.test/tmf-api/productOrderingManagement/v5"
    monkeypatch.setenv("PRODUCT_ORDERING_BASE_URL", base_url)
    monkeypatch.setenv("GALAXY_PRODUCT_ORDERING_API_URL", "https://decoy.test/wrong")
    created: list[str] = []
    calls: list[str] = []

    class _FakeClient:
        def __init__(self, *, base_url: str) -> None:
            created.append(base_url)

        def get_product_order(self, product_order_id: str) -> dict[str, Any]:
            calls.append(product_order_id)
            return _product_order(product_order_id=product_order_id)

    monkeypatch.setattr(
        "orchestration.upstream_client.ProductOrderingClient", _FakeClient
    )
    _seed_plan(
        dsql,
        _plan_row(
            acceptance_date="2027-01-15T00:00:00+00:00",
            lead_time_days=14,
            product_dependencies=[],
        ),
    )
    _seed_item(
        dsql,
        _item_row(
            requested_date="2027-03-31T00:00:00+00:00",
            due_date="2027-03-31T00:00:00+00:00",
            committed_date=None,
            forecast_date="2027-01-29T00:00:00+00:00",
            sla_basis_date="2027-01-29T00:00:00+00:00",
            sla_basis_source="leadTimeFallback",
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
        ),
    )

    sweeper.handler({}, None)

    assert created == [base_url]
    assert calls == [PRODUCT_ORDER_ID]
