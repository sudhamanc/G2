"""Four-date evaluation tests (add-four-date-model, task 3.6).

Covers the coordinator's ``ProductOrderAttributeValueChangeEvent`` date-refresh
branch and the plan-scoped evaluation transaction inside ``_advance_plan``:

- committed date flows to every item without a rebuild (one date-change event
  per affected item, no second plan);
- revision of the requested date updates the items with an unchanged forecast;
- late completion recomputes every downstream forecast (2027-02-20) and leaves
  an unrelated item unchanged;
- early completion does not move the forecast earlier;
- exactly one at-risk raise per item and no republish on repeated evaluation;
- extending the committed date clears at-risk and slippage jeopardy once each;
- redelivered events publish nothing; malformed/unknown envelopes are
  permanent acks; transient failures release the claim; an OCC conflict rolls
  back outbox rows.

Every branch re-reads the current order/plan/item state from the in-memory
DSQL (the event is a trigger, not a data source). The scheduling defaults and
the evaluation clock are deterministic fixed values.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from orchestration import coordinator

from .conftest import (
    ITEM_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ITEM_ID,
    seed_item,
    seed_plan,
)

#: The fixed evaluation clock for the date-refresh tests (before the fallback
#: basis 2027-01-29 and the committed basis 2027-02-20).
DEFAULT_NOW = datetime(2027, 1, 20, tzinfo=UTC)

BASE_DETAIL = {
    "specversion": "1.0",
    "datacontenttype": "application/json",
    "correlationid": "corr-test",
}

#: source component → the delivery queue consumer id (the queue name suffix).
_SOURCE_CONSUMER = {
    "urn:galaxy:service-ordering": "orchestration-so",
    "urn:galaxy:product-ordering": "orchestration-po",
    "urn:galaxy:orchestration": "orchestration-self",
}


class _FixedSchedulingDefaults:
    """A scheduling-defaults provider (shipped 14-day lead time / window 0)."""

    def __init__(self, *, at_risk_window_days: int = 0) -> None:
        self._defaults = parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": 14,
                    "atRiskWindowDays": at_risk_window_days,
                }
            )
        )

    def get(self) -> SchedulingDefaults:
        return self._defaults


@pytest.fixture(autouse=True)
def _scheduling_defaults() -> Iterator[_FixedSchedulingDefaults]:
    """Inject a deterministic scheduling-defaults reader so no evaluation
    reaches SSM."""
    reader = _FixedSchedulingDefaults()
    set_scheduling_defaults_reader(reader)
    yield reader
    reset_scheduling_defaults_reader()


def _set_clock(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    """Freeze the coordinator's evaluation clock at ``instant``."""
    monkeypatch.setattr(coordinator, "_now", lambda: instant, raising=False)


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, DEFAULT_NOW)


# --------------------------------------------------------------------------
# Helpers: envelopes, records, seeding, small assertions
# --------------------------------------------------------------------------


def _dt(value: Any) -> datetime | None:
    """Normalise a stored ISO instant (or a datetime) to tz-aware UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _record(
    detail: dict[str, Any],
    *,
    message_id: str | None = None,
    queue_suffix: str | None = None,
) -> dict[str, Any]:
    """Wrap a CloudEvents ``detail`` in the EventBridge + SQS delivery record
    shape (the queue is derived from the envelope's source registration)."""
    source = detail.get("source")
    consumer_id = _SOURCE_CONSUMER.get(str(source), "orchestration-so")
    if queue_suffix is not None:
        consumer_id = f"orchestration-{queue_suffix}"
    arn = f"arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-{consumer_id}"
    return {
        "messageId": message_id or str(uuid.uuid4()),
        "body": json.dumps({"detail": detail}),
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": arn,
    }


def _envelope(
    *,
    event_type: str,
    source: str,
    subject: str,
    orderid: str | None = PRODUCT_ORDER_ID,
    event_id: str | None = None,
    **data_event: Any,
) -> dict[str, Any]:
    event_id = event_id or str(uuid.uuid4())
    detail: dict[str, Any] = dict(BASE_DETAIL)
    detail.update(
        {
            "id": event_id,
            "source": source,
            "type": event_type,
            "subject": subject,
            "data": {
                "eventId": event_id,
                "eventType": event_type.rsplit(".", 1)[-1],
                "event": data_event,
            },
        }
    )
    if orderid is not None:
        detail["orderid"] = orderid
    return detail


def _product_order_attribute_change(
    *,
    event_id: str | None = None,
    orderid: str | None = PRODUCT_ORDER_ID,
) -> dict[str, Any]:
    return _envelope(
        event_type="galaxy.product-ordering.ProductOrderAttributeValueChangeEvent",
        source="urn:galaxy:product-ordering",
        subject=PRODUCT_ORDER_ID,
        orderid=orderid,
        event_id=event_id,
        productOrder={
            "id": PRODUCT_ORDER_ID,
            "expectedCompletionDate": None,
            "requestedCompletionDate": None,
            "changedFields": ["expectedCompletionDate"],
        },
    )


def _item_state_change(
    item_id: str, state: str, *, event_id: str | None = None
) -> dict[str, Any]:
    return _envelope(
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        source="urn:galaxy:orchestration",
        subject=item_id,
        event_id=event_id,
        planItem={"id": item_id, "planId": PLAN_ID, "state": state},
    )


def _run(handler_event: dict[str, Any]) -> dict[str, Any]:
    return coordinator.handler(handler_event, None)


def _seed_plan_snapshot(
    dsql: Any,
    *,
    plan_id: str = PLAN_ID,
    state: str = "active",
    acceptance_date: str | None = "2027-01-15T00:00:00+00:00",
    lead_time_days: int | None = 14,
    product_dependencies: list[dict[str, Any]] | None = None,
) -> None:
    seed_plan(dsql, plan_id=plan_id, state=state)
    row = next(
        entry for entry in dsql.tables["orchestration_plan"] if entry["id"] == plan_id
    )
    row["acceptance_date"] = acceptance_date
    row["lead_time_days"] = lead_time_days
    row["product_dependencies"] = product_dependencies or []


def _seed_four_date_item(
    dsql: Any,
    *,
    item_id: str = ITEM_ID,
    state: str = "running",
    depends_on: list[str] | None = None,
    requested_date: str | None = "2027-03-31T00:00:00+00:00",
    committed_date: str | None = None,
    forecast_date: str | None = "2027-01-29T00:00:00+00:00",
    actual_date: str | None = None,
    sla_basis_date: str | None = "2027-01-29T00:00:00+00:00",
    sla_basis_source: str | None = "leadTimeFallback",
    at_risk: bool = False,
    overdue: bool = False,
    derived_status: str | None = "onTrack",
    step_timer_jeopardy: bool = False,
    slippage_jeopardy: bool = False,
    hold_jeopardy: bool = False,
    fallout_jeopardy: bool = False,
    jeopardy: bool = False,
    jeopardy_reason: str | None = None,
    jeopardy_raised_at: str | None = None,
    product_order_item_id: str | None = None,
    service_order_item_id: str = SERVICE_ORDER_ITEM_ID,
    step_id: str = "design-connectivity",
) -> None:
    seed_item(
        dsql,
        item_id=item_id,
        state=state,
        depends_on=depends_on if depends_on is not None else [],
        step_id=step_id,
        service_order_item_id=service_order_item_id,
    )
    row = next(
        entry
        for entry in dsql.tables["orchestration_plan_item"]
        if entry["id"] == item_id
    )
    row.update(
        {
            "product_order_item_id": product_order_item_id,
            "requested_date": requested_date,
            "due_date": requested_date,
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
            "jeopardy": jeopardy,
            "jeopardy_reason": jeopardy_reason,
            "jeopardy_raised_at": jeopardy_raised_at,
        }
    )


def _item_row(dsql: Any, item_id: str = ITEM_ID) -> dict[str, Any]:
    return next(
        entry
        for entry in dsql.tables["orchestration_plan_item"]
        if entry["id"] == item_id
    )


def _outbox_envelopes(dsql: Any, event_type: str | None = None) -> list[dict[str, Any]]:
    envelopes = [row["payload"] for row in dsql.tables.get("orchestration_outbox", [])]
    if event_type is None:
        return envelopes
    suffix = f".{event_type}"
    return [env for env in envelopes if str(env["type"]).endswith(suffix)]


def _audit_entries(dsql: Any, action: str) -> list[dict[str, Any]]:
    return [
        row
        for row in dsql.tables.get("orchestration_audit_record", [])
        if row.get("action") == action
    ]


def _product_order(
    *,
    creation_date: str = "2027-01-15T00:00:00+00:00",
    requested_completion_date: str | None = "2027-03-31T00:00:00+00:00",
    expected_completion_date: str | None = None,
) -> dict[str, Any]:
    order: dict[str, Any] = {
        "id": PRODUCT_ORDER_ID,
        "href": f"/tmf-api/productOrderingManagement/v5/productOrder/{PRODUCT_ORDER_ID}",
        "@type": "ProductOrder",
        "state": "inProgress",
        "creationDate": creation_date,
        "productOrderItem": [{"id": "1"}],
    }
    if requested_completion_date is not None:
        order["requestedCompletionDate"] = requested_completion_date
    if expected_completion_date is not None:
        order["expectedCompletionDate"] = expected_completion_date
    return order


# ==========================================================================
# Date-refresh branch: committed / requested date flows on the order event
# ==========================================================================

PI_1 = "11111111-0000-4000-8000-000000000001"
PI_2 = "22222222-0000-4000-8000-000000000002"


def test_committed_date_flows_to_every_item_without_a_rebuild(
    dsql: Any, product_ordering: Any, publisher: Any, dedupe: Any
) -> None:
    """Spec scenario "A committed date set on the order flows to items without
    a rebuild": the event refreshes committed/requested dates and the SLA basis
    on every item, writes one ``PlanItemDateChangeEvent`` per affected item and
    builds no second plan."""
    _seed_plan_snapshot(dsql)
    for item_id in (PI_1, PI_2):
        _seed_four_date_item(
            dsql,
            item_id=item_id,
            state="running",
            committed_date=None,
            sla_basis_date="2027-01-29T00:00:00+00:00",
            sla_basis_source="leadTimeFallback",
        )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-20T00:00:00+00:00"
    )

    detail = _product_order_attribute_change()
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    # No second plan is built.
    assert len(dsql.tables["orchestration_plan"]) == 1
    assert _outbox_envelopes(dsql, "OrchestrationPlanCreateEvent") == []

    # Every item carries the committed date and the committed SLA basis.
    for item_id in (PI_1, PI_2):
        row = _item_row(dsql, item_id)
        assert _dt(row["requested_date"]) == _dt("2027-03-31T00:00:00+00:00")
        assert _dt(row["due_date"]) == _dt("2027-03-31T00:00:00+00:00")
        assert _dt(row["committed_date"]) == _dt("2027-02-20T00:00:00+00:00")
        assert _dt(row["sla_basis_date"]) == _dt("2027-02-20T00:00:00+00:00")
        assert row["sla_basis_source"] == "committed"
        assert _dt(row["forecast_date"]) == _dt("2027-01-29T00:00:00+00:00")
        assert row["at_risk"] is False
        assert row["overdue"] is False
        assert row["derived_status"] == "onTrack"

    # Exactly one PlanItemDateChangeEvent per affected item.
    date_events = _outbox_envelopes(dsql, "PlanItemDateChangeEvent")
    assert len(date_events) == 2
    assert {env["subject"] for env in date_events} == {PI_1, PI_2}
    for env in date_events:
        body = env["data"]["event"]["planItem"]
        assert _dt(body["committedDate"]) == _dt("2027-02-20T00:00:00+00:00")
        assert _dt(body["requestedDate"]) == _dt("2027-03-31T00:00:00+00:00")
        assert _dt(body["forecastDate"]) == _dt("2027-01-29T00:00:00+00:00")
        assert _dt(body["slaBasisDate"]) == _dt("2027-02-20T00:00:00+00:00")
        assert body["slaBasisSource"] == "committed"
        assert body["derivedStatus"] == "onTrack"
        assert env["orderid"] == PRODUCT_ORDER_ID
        assert env["correlationid"] == "corr-test"
    # Published post-commit.
    published_dates = [
        env
        for env in publisher.published
        if env["type"] == "galaxy.orchestration.PlanItemDateChangeEvent"
    ]
    assert len(published_dates) == 2


def test_revision_requested_date_updates_items_with_unchanged_forecast(
    dsql: Any, product_ordering: Any, dedupe: Any
) -> None:
    """Spec scenario "A revision of the requested date updates the items": the
    requested/`due` dates move to 2027-04-15, the computed forecast and the
    SLA basis stay unchanged."""
    _seed_plan_snapshot(dsql)
    _seed_four_date_item(
        dsql,
        item_id=PI_1,
        state="running",
        requested_date="2027-03-31T00:00:00+00:00",
        committed_date=None,
        forecast_date="2027-01-29T00:00:00+00:00",
        sla_basis_date="2027-01-29T00:00:00+00:00",
        sla_basis_source="leadTimeFallback",
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        requested_completion_date="2027-04-15T00:00:00+00:00"
    )

    detail = _product_order_attribute_change()
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    row = _item_row(dsql, PI_1)
    assert _dt(row["requested_date"]) == _dt("2027-04-15T00:00:00+00:00")
    assert _dt(row["due_date"]) == _dt("2027-04-15T00:00:00+00:00")
    assert _dt(row["forecast_date"]) == _dt("2027-01-29T00:00:00+00:00")
    assert row["committed_date"] is None
    assert _dt(row["sla_basis_date"]) == _dt("2027-01-29T00:00:00+00:00")
    assert row["sla_basis_source"] == "leadTimeFallback"
    assert row["derived_status"] == "onTrack"

    date_events = _outbox_envelopes(dsql, "PlanItemDateChangeEvent")
    assert len(date_events) == 1
    body = date_events[0]["data"]["event"]["planItem"]
    assert _dt(body["requestedDate"]) == _dt("2027-04-15T00:00:00+00:00")
    assert _dt(body["forecastDate"]) == _dt("2027-01-29T00:00:00+00:00")
    assert body["committedDate"] is None


def test_extending_the_committed_date_clears_at_risk_and_slippage_jeopardy_once_each(
    dsql: Any, product_ordering: Any, dedupe: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenarios "Extending the committed date clears At-Risk" and
    "Recovery clears slippage jeopardy": the committed date moves to 2027-03-10,
    At-Risk and slippage jeopardy each clear with exactly one event."""
    _set_clock(monkeypatch, datetime(2027, 2, 1, tzinfo=UTC))
    _seed_plan_snapshot(dsql)
    _seed_four_date_item(
        dsql,
        item_id=PI_1,
        state="running",
        committed_date="2027-02-20T00:00:00+00:00",
        forecast_date="2027-02-25T00:00:00+00:00",
        sla_basis_date="2027-02-20T00:00:00+00:00",
        sla_basis_source="committed",
        at_risk=True,
        overdue=False,
        derived_status="atRisk",
        slippage_jeopardy=True,
        jeopardy=True,
        jeopardy_reason="forecast-slippage",
        jeopardy_raised_at="2027-01-20T00:00:00+00:00",
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-03-10T00:00:00+00:00"
    )

    detail = _product_order_attribute_change()
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    row = _item_row(dsql, PI_1)
    assert _dt(row["committed_date"]) == _dt("2027-03-10T00:00:00+00:00")
    assert _dt(row["sla_basis_date"]) == _dt("2027-03-10T00:00:00+00:00")
    assert row["sla_basis_source"] == "committed"
    assert row["at_risk"] is False
    assert row["overdue"] is False
    assert row["derived_status"] == "onTrack"
    assert row["slippage_jeopardy"] is False
    assert row["jeopardy"] is False
    assert row["jeopardy_reason"] is None

    # Exactly one at-risk clear (committed date extended).
    cleared_at_risk = _outbox_envelopes(dsql, "PlanItemAtRiskClearedEvent")
    assert len(cleared_at_risk) == 1
    assert cleared_at_risk[0]["subject"] == PI_1
    body = cleared_at_risk[0]["data"]["event"]["planItem"]
    assert body["atRisk"] is False
    assert body["reason"] == "committed-date-extended"
    assert _dt(body["forecastDate"]) == _dt("2027-02-25T00:00:00+00:00")
    assert _dt(body["slaBasisDate"]) == _dt("2027-03-10T00:00:00+00:00")
    assert body["derivedStatus"] == "onTrack"
    assert cleared_at_risk[0]["orderid"] == PRODUCT_ORDER_ID
    assert cleared_at_risk[0]["correlationid"] == "corr-test"
    assert _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent") == []

    # Exactly one jeopardy clear (recovery from slippage).
    cleared_jeopardy = _outbox_envelopes(dsql, "PlanJeopardyClearedEvent")
    assert len(cleared_jeopardy) == 1
    assert cleared_jeopardy[0]["subject"] == PI_1
    j_body = cleared_jeopardy[0]["data"]["event"]["planItem"]
    assert j_body["jeopardy"] is False
    assert j_body["reason"] == "recovered"
    assert _dt(j_body["slaBasisDate"]) == _dt("2027-03-10T00:00:00+00:00")
    assert _outbox_envelopes(dsql, "PlanJeopardyRaisedEvent") == []

    # One date-change event for the committed/basis change.
    assert len(_outbox_envelopes(dsql, "PlanItemDateChangeEvent")) == 1

    # The jeopardy clear is audited once.
    audits = _audit_entries(dsql, "jeopardyCleared")
    assert len(audits) == 1
    assert audits[0]["context"]["reason"] == "recovered"


def test_at_risk_raised_once_per_item_and_not_republished_on_repeated_evaluation(
    dsql: Any, product_ordering: Any, dedupe: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "Repeated evaluation does not republish an already-raised
    At-Risk": setting the committed date to 2027-02-20 with forecast
    2027-03-01 raises At-Risk once per item; a repeated evaluation with
    unchanged dates publishes nothing."""
    _set_clock(monkeypatch, datetime(2027, 2, 1, tzinfo=UTC))
    _seed_plan_snapshot(dsql, acceptance_date="2027-02-15T00:00:00+00:00")
    for item_id in (PI_1, PI_2):
        _seed_four_date_item(
            dsql,
            item_id=item_id,
            state="running",
            committed_date=None,
            forecast_date="2027-03-01T00:00:00+00:00",
            sla_basis_date="2027-03-01T00:00:00+00:00",
            sla_basis_source="leadTimeFallback",
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
        )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        creation_date="2027-02-15T00:00:00+00:00",
        expected_completion_date="2027-02-20T00:00:00+00:00",
    )

    detail = _product_order_attribute_change()
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    raised = _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")
    assert len(raised) == 2
    assert {env["subject"] for env in raised} == {PI_1, PI_2}
    for env in raised:
        body = env["data"]["event"]["planItem"]
        assert body["atRisk"] is True
        assert body["reason"] == "forecast-past-basis"
        assert _dt(body["slaBasisDate"]) == _dt("2027-02-20T00:00:00+00:00")
        assert body["derivedStatus"] == "atRisk"
        assert env["orderid"] == PRODUCT_ORDER_ID
        assert env["correlationid"] == "corr-test"

    for item_id in (PI_1, PI_2):
        row = _item_row(dsql, item_id)
        assert row["at_risk"] is True
        assert row["derived_status"] == "atRisk"
        assert row["slippage_jeopardy"] is True

    raised_events = len(_outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent"))
    outbox_before = len(dsql.tables.get("orchestration_outbox", []))
    # A repeated evaluation with unchanged dates and a distinct event id.
    second = _product_order_attribute_change(event_id=str(uuid.uuid4()))
    result = _run({"Records": [_record(second)]})
    assert result == {"batchItemFailures": []}
    assert len(_outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")) == raised_events
    assert len(dsql.tables.get("orchestration_outbox", [])) == outbox_before


def test_redelivered_event_publishes_nothing(
    dsql: Any, product_ordering: Any, dedupe: Any, publisher: Any
) -> None:
    """Spec scenario "A redelivered event publishes no date-change event": the
    same event id redelivered is deduped and publishes nothing."""
    _seed_plan_snapshot(dsql)
    _seed_four_date_item(
        dsql,
        item_id=PI_1,
        state="running",
        committed_date=None,
        sla_basis_date="2027-01-29T00:00:00+00:00",
        sla_basis_source="leadTimeFallback",
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-20T00:00:00+00:00"
    )
    detail = _product_order_attribute_change()
    first = _run({"Records": [_record(detail)]})
    assert first == {"batchItemFailures": []}
    outbox_after_first = len(dsql.tables.get("orchestration_outbox", []))
    published_after_first = len(publisher.published)
    assert outbox_after_first >= 1

    second = _run({"Records": [_record(detail)]})
    assert second == {"batchItemFailures": []}
    assert len(dsql.tables.get("orchestration_outbox", [])) == outbox_after_first
    assert len(publisher.published) == published_after_first
    # The stored dates did not change on the redelivery.
    row = _item_row(dsql, PI_1)
    assert _dt(row["committed_date"]) == _dt("2027-02-20T00:00:00+00:00")


def test_unknown_product_ordering_event_type_is_a_permanent_ack(
    dsql: Any, product_ordering: Any, dedupe: Any
) -> None:
    """TM-ORCH-04: an unknown type on the product-ordering delivery queue is a
    permanent reject — acked, never executed, no partial write, no event."""
    _seed_plan_snapshot(dsql)
    _seed_four_date_item(dsql, item_id=PI_1, committed_date=None)
    detail = _envelope(
        event_type="galaxy.product-ordering.SomeUnknownEvent",
        source="urn:galaxy:product-ordering",
        subject=PRODUCT_ORDER_ID,
        orderid=PRODUCT_ORDER_ID,
    )
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}  # acked, not failed
    assert _outbox_envelopes(dsql) == []
    assert _item_row(dsql, PI_1)["committed_date"] is None


def test_malformed_attribute_change_envelope_is_a_permanent_ack(
    dsql: Any, product_ordering: Any, dedupe: Any
) -> None:
    """A product-order attribute-change event without the ``orderid`` extension
    is malformed: a permanent ack, no write, no event."""
    _seed_plan_snapshot(dsql)
    _seed_four_date_item(dsql, item_id=PI_1, committed_date=None)
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-20T00:00:00+00:00"
    )
    detail = _product_order_attribute_change(orderid=None)
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}  # acked, not failed
    assert _outbox_envelopes(dsql) == []
    assert _item_row(dsql, PI_1)["committed_date"] is None
    # The event never reached the order read.
    assert product_ordering.calls == []


def test_date_change_for_an_order_without_a_plan_is_acked_without_a_plan(
    dsql: Any, product_ordering: Any, dedupe: Any
) -> None:
    """An event for an order that has no plan is a log+ack ``no-plan`` — no
    plan is built and nothing is published."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-20T00:00:00+00:00"
    )
    detail = _product_order_attribute_change()
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}
    assert dsql.tables.get("orchestration_plan", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []


def test_transient_order_read_releases_the_claim(
    dsql: Any,
    product_ordering: Any,
    dedupe: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient (503) product-order read releases the dedupe claim so the
    message redelivers (batch item failure), writing nothing."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _seed_plan_snapshot(dsql)
    _seed_four_date_item(dsql, item_id=PI_1, committed_date=None)

    def _unavailable(_order_id: str) -> dict[str, Any]:
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE, message="unavailable")

    monkeypatch.setattr(product_ordering, "get_product_order", _unavailable)
    detail = _product_order_attribute_change()
    result = _run({"Records": [_record(detail)]})
    assert len(result["batchItemFailures"]) == 1  # transient → redelivery
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" not in dedupe.items
    assert _outbox_envelopes(dsql) == []
    assert _item_row(dsql, PI_1)["committed_date"] is None


def test_occ_conflict_rolls_back_outbox_rows(
    dsql: Any, product_ordering: Any, dedupe: Any
) -> None:
    """A persistent OCC conflict on the outbox insert rolls back the whole
    plan-scoped transaction: no outbox row and no item change escape; the
    claim is released and the batch item fails for redelivery."""
    _seed_plan_snapshot(dsql)
    _seed_four_date_item(
        dsql,
        item_id=PI_1,
        state="running",
        committed_date=None,
        sla_basis_date="2027-01-29T00:00:00+00:00",
        sla_basis_source="leadTimeFallback",
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-20T00:00:00+00:00"
    )
    detail = _product_order_attribute_change()
    dsql.fail_with_conflict("INSERT INTO orchestration_outbox")
    result = _run({"Records": [_record(detail)]})
    assert len(result["batchItemFailures"]) == 1  # transient → redelivery
    assert dsql.tables.get("orchestration_outbox", []) == []
    row = _item_row(dsql, PI_1)
    assert row["committed_date"] is None
    assert _dt(row["sla_basis_date"]) == _dt("2027-01-29T00:00:00+00:00")
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" not in dedupe.items


def test_occ_conflict_retries_without_duplicate_events(
    dsql: Any, product_ordering: Any, dedupe: Any
) -> None:
    """A single OCC conflict aborts the first attempt (its outbox row rolls
    back); the whole transaction retries and writes exactly one event."""
    _seed_plan_snapshot(dsql)
    _seed_four_date_item(
        dsql,
        item_id=PI_1,
        state="running",
        committed_date=None,
        sla_basis_date="2027-01-29T00:00:00+00:00",
        sla_basis_source="leadTimeFallback",
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-20T00:00:00+00:00"
    )
    detail = _product_order_attribute_change()
    dsql.fail_with_conflict("INSERT INTO orchestration_outbox", times=1)
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}
    assert len(_outbox_envelopes(dsql, "PlanItemDateChangeEvent")) == 1
    assert _dt(_item_row(dsql, PI_1)["committed_date"]) == _dt(
        "2027-02-20T00:00:00+00:00"
    )


# ==========================================================================
# Advance evaluation transaction: forecasts, derived status and jeopardy
# ==========================================================================

PI_A = "aaaaaaaa-0000-4000-8000-000000000001"
PI_B = "bbbbbbbb-0000-4000-8000-000000000002"
PI_C = "cccccccc-0000-4000-8000-000000000003"
PI_D = "dddddddd-0000-4000-8000-000000000004"


def _seed_four_date_plan_items(
    dsql: Any,
    *,
    committed_date: str | None,
    commission_sla: bool,
    forecast: str = "2027-01-29T00:00:00+00:00",
) -> None:
    """Seed the plan snapshot and the four plan items of the completion
    scenarios: pi-a and pi-d independent, pi-b depends on pi-a, pi-c on pi-b.
    pi-a is already completed by the durable execution's ``complete-item`` step
    (task 3.8) with its actual date recorded."""
    _seed_plan_snapshot(
        dsql,
        acceptance_date="2027-01-15T00:00:00+00:00",
        lead_time_days=14,
    )
    basis_source = "committed" if commission_sla else "leadTimeFallback"
    basis_date = committed_date or "2027-01-29T00:00:00+00:00"
    for item_id, depends_on in (
        (PI_A, []),
        (PI_B, [PI_A]),
        (PI_C, [PI_B]),
        (PI_D, []),
    ):
        _seed_four_date_item(
            dsql,
            item_id=item_id,
            state="pending" if item_id != PI_D else "running",
            depends_on=depends_on,
            committed_date=committed_date,
            forecast_date=forecast,
            sla_basis_date=basis_date,
            sla_basis_source=basis_source,
            at_risk=False,
            overdue=False,
            derived_status="onTrack",
        )


def test_late_completion_recomputes_downstream_forecasts_and_leaves_unrelated_item_unchanged(
    dsql: Any, dedupe: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "A late completion recomputes every downstream forecast":
    pi-a completes at 2027-02-20, pi-b and pi-c recompute to 2027-02-20, an
    unrelated pi-d keeps 2027-01-29 and the trigger item pi-a is not
    re-announced."""
    _set_clock(monkeypatch, datetime(2027, 2, 1, tzinfo=UTC))
    _seed_four_date_plan_items(
        dsql,
        committed_date="2027-02-25T00:00:00+00:00",
        commission_sla=True,
    )
    # The durable execution's complete-item step already recorded pi-a.
    row_a = _item_row(dsql, PI_A)
    row_a.update(
        {
            "state": "completed",
            "actual_date": "2027-02-20T00:00:00+00:00",
            "forecast_date": "2027-02-20T00:00:00+00:00",
            "derived_status": "complete",
        }
    )

    detail = _item_state_change(PI_A, "completed")
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    assert _dt(_item_row(dsql, PI_B)["forecast_date"]) == _dt(
        "2027-02-20T00:00:00+00:00"
    )
    assert _dt(_item_row(dsql, PI_C)["forecast_date"]) == _dt(
        "2027-02-20T00:00:00+00:00"
    )
    assert _dt(_item_row(dsql, PI_D)["forecast_date"]) == _dt(
        "2027-01-29T00:00:00+00:00"
    )
    # The trigger item pi-a is final: not re-announced by the evaluation.
    assert _dt(_item_row(dsql, PI_A)["forecast_date"]) == _dt(
        "2027-02-20T00:00:00+00:00"
    )
    # Only the downstream forecasts changed (pi-d unchanged).
    date_events = _outbox_envelopes(dsql, "PlanItemDateChangeEvent")
    assert len(date_events) == 2
    assert {env["subject"] for env in date_events} == {PI_B, PI_C}
    for env in date_events:
        body = env["data"]["event"]["planItem"]
        assert _dt(body["forecastDate"]) == _dt("2027-02-20T00:00:00+00:00")
        assert env["orderid"] == PRODUCT_ORDER_ID
        assert env["correlationid"] == "corr-test"
    assert _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent") == []
    assert _outbox_envelopes(dsql, "PlanJeopardyRaisedEvent") == []


def test_early_completion_does_not_move_the_forecast_earlier(
    dsql: Any, dedupe: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "An early completion does not move the forecast before
    the expected delivery date": pi-a completes at 2027-01-20 whose product
    floor is 2027-01-29, so pi-b keeps 2027-01-29 and no date-change event is
    published."""
    _set_clock(monkeypatch, datetime(2027, 1, 25, tzinfo=UTC))
    _seed_four_date_plan_items(dsql, committed_date=None, commission_sla=False)
    row_a = _item_row(dsql, PI_A)
    row_a.update(
        {
            "state": "completed",
            "actual_date": "2027-01-20T00:00:00+00:00",
            "forecast_date": "2027-01-20T00:00:00+00:00",
            "derived_status": "complete",
        }
    )

    detail = _item_state_change(PI_A, "completed")
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    row_b = _item_row(dsql, PI_B)
    assert _dt(row_b["forecast_date"]) == _dt("2027-01-29T00:00:00+00:00")
    assert row_b["derived_status"] == "onTrack"
    assert _outbox_envelopes(dsql, "PlanItemDateChangeEvent") == []
    assert _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent") == []


def test_advance_evaluation_raises_at_risk_once_on_forecast_slippage(
    dsql: Any, dedupe: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenarios "Forecast slippage raises jeopardy" and "Repeated
    evaluation does not republish an already-raised At-Risk": a late completion
    pushes the downstream items pi-b and pi-c past the committed basis
    2027-02-20, raising At-Risk and slippage jeopardy exactly once per item; a
    repeated evaluation with unchanged inputs publishes nothing."""
    _set_clock(monkeypatch, datetime(2027, 2, 1, tzinfo=UTC))
    _seed_four_date_plan_items(
        dsql,
        committed_date="2027-02-20T00:00:00+00:00",
        commission_sla=True,
    )
    row_a = _item_row(dsql, PI_A)
    row_a.update(
        {
            "state": "completed",
            "actual_date": "2027-02-25T00:00:00+00:00",
            "forecast_date": "2027-02-25T00:00:00+00:00",
            "derived_status": "complete",
        }
    )

    detail = _item_state_change(PI_A, "completed")
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    # Every downstream item (pi-b and its dependent pi-c) slips to 2027-02-25
    # past the committed basis 2027-02-20 and raises At-Risk + slippage
    # jeopardy exactly once per item; the unrelated pi-d stays on track.
    for item_id in (PI_B, PI_C):
        row = _item_row(dsql, item_id)
        assert _dt(row["forecast_date"]) == _dt("2027-02-25T00:00:00+00:00")
        assert row["at_risk"] is True
        assert row["overdue"] is False
        assert row["derived_status"] == "atRisk"
        assert row["slippage_jeopardy"] is True
        assert row["jeopardy"] is True
        assert row["jeopardy_reason"] == "forecast-slippage"
    row_d = _item_row(dsql, PI_D)
    assert _dt(row_d["forecast_date"]) == _dt("2027-01-29T00:00:00+00:00")
    assert row_d["at_risk"] is False
    assert row_d["derived_status"] == "onTrack"
    assert row_d["jeopardy"] is False

    raised_at_risk = _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")
    assert len(raised_at_risk) == 2
    assert {env["subject"] for env in raised_at_risk} == {PI_B, PI_C}
    for env in raised_at_risk:
        at_risk_body = env["data"]["event"]["planItem"]
        assert at_risk_body["atRisk"] is True
        assert at_risk_body["reason"] == "forecast-past-basis"
        assert _dt(at_risk_body["forecastDate"]) == _dt("2027-02-25T00:00:00+00:00")
        assert _dt(at_risk_body["slaBasisDate"]) == _dt("2027-02-20T00:00:00+00:00")
        assert at_risk_body["derivedStatus"] == "atRisk"
        assert env["orderid"] == PRODUCT_ORDER_ID
        assert env["correlationid"] == "corr-test"

    raised_jeopardy = _outbox_envelopes(dsql, "PlanJeopardyRaisedEvent")
    assert len(raised_jeopardy) == 2
    assert {env["subject"] for env in raised_jeopardy} == {PI_B, PI_C}
    for env in raised_jeopardy:
        j_body = env["data"]["event"]["planItem"]
        assert j_body["jeopardy"] is True
        assert j_body["reason"] == "forecast-slippage"
        assert _dt(j_body["slaBasisDate"]) == _dt("2027-02-20T00:00:00+00:00")

    audits = _audit_entries(dsql, "jeopardyRaised")
    assert len(audits) == 2
    assert all(entry["context"]["reason"] == "forecast-slippage" for entry in audits)

    # A repeated evaluation with unchanged inputs publishes nothing further.
    counts_before = (
        len(_outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")),
        len(_outbox_envelopes(dsql, "PlanJeopardyRaisedEvent")),
        len(_outbox_envelopes(dsql, "PlanItemDateChangeEvent")),
    )
    second = _item_state_change(PI_D, "running", event_id=str(uuid.uuid4()))
    result = _run({"Records": [_record(second)]})
    assert result == {"batchItemFailures": []}
    assert (
        len(_outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")),
        len(_outbox_envelopes(dsql, "PlanJeopardyRaisedEvent")),
        len(_outbox_envelopes(dsql, "PlanItemDateChangeEvent")),
    ) == counts_before
