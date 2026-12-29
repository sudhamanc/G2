"""Unit tests for the four-date consumer branches (add-four-date-model,
task 4.5).

Covers the project-management spec scenarios "A committed date on the order
updates the site service and milestone", "A late completion recomputes
downstream forecasts", "Redelivered events do not change or duplicate
forecasts", "A cancelled order shows Cancelled and never derives Overdue or
At-Risk", "A site date change publishes a site state-change event", "A
milestone date change publishes a milestone state-change event" and the
consumer classification rules of design › Workflows:

- the branch is selected by the consuming queue's component (advisory A-4:
  `eventSourceARN` names the delivery queue; an unknown or missing queue is a
  permanent ack);
- the orchestration branch validates `detail.source` (`urn:galaxy:orchestration`)
  and a known type set; malformed envelopes, unknown types and malformed
  payloads are permanent acks (no SQL, no write, no event, no claim);
- the `(orderid, productOrderItemId)` pair is the only mapping key: an order
  not linked yet is transient (batch item failure, redelivered, no partial
  write) and an unknown item is a permanent ack;
- `jeopardyReason` is normalized through `domain._normalize_jeopardy_reason`.

Deterministic seam: the shared fixed UTC clock (`projection._now`) and the
scheduling-defaults reader provider; no sleeps and no AWS.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import make_order
from galaxy_common import db
from galaxy_common.observability import use_correlation
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)

from project_management import consumer, deps, projection, repository

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000541"
PLAN_ID = "f1e2d3c4-0000-4000-8000-000000000541"
PLAN_ITEM_ID = "9a8b7c6d-0000-4000-8000-000000000541"

#: The two delivery queues on the consumer function (advisory A-4: the hub
#: derives the queue name `galaxy-eventhub-<consumerId>`; each queue is fed by
#: one registration — one component).
PRODUCT_ORDERING_QUEUE = (
    "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-project-management"
)
ORCHESTRATION_QUEUE = (
    "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-project-management-orch"
)
UNKNOWN_QUEUE = (
    "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-project-management-other"
)

ACCEPTED = datetime(2027, 1, 15, tzinfo=UTC)
REQUESTED = datetime(2027, 3, 31, tzinfo=UTC)
FALLBACK_BASIS = datetime(2027, 1, 29, tzinfo=UTC)
COMMITTED = datetime(2027, 2, 20, tzinfo=UTC)
ACTUAL = datetime(2027, 2, 10, tzinfo=UTC)
#: B reliesOn A; A completes 2027-02-10 → B forecasts 2027-02-10 + 14 days.
DEPENDENT_FORECAST = datetime(2027, 2, 24, tzinfo=UTC)

SITE_STATE_CHANGE = "galaxy.project-management.SiteStateChangeEvent"
MILESTONE_STATE_CHANGE = "galaxy.project-management.MilestoneStateChangeEvent"

PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE = (
    "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
)
PLAN_ITEM_DATE_CHANGE = "galaxy.orchestration.PlanItemDateChangeEvent"
PLAN_ITEM_STATE_CHANGE = "galaxy.orchestration.PlanItemStateChangeEvent"
PLAN_ITEM_AT_RISK_RAISED = "galaxy.orchestration.PlanItemAtRiskRaisedEvent"
PLAN_ITEM_AT_RISK_CLEARED = "galaxy.orchestration.PlanItemAtRiskClearedEvent"
PLAN_ITEM_FALLOUT = "galaxy.orchestration.PlanItemFalloutEvent"
PLAN_JEOPARDY_RAISED = "galaxy.orchestration.PlanJeopardyRaisedEvent"
PLAN_JEOPARDY_CLEARED = "galaxy.orchestration.PlanJeopardyClearedEvent"
PLAN_STATE_CHANGE = "galaxy.orchestration.OrchestrationPlanStateChangeEvent"


# --------------------------------------------------------------------------
# Deterministic seams (fixed UTC clock + scheduling-defaults provider)
# --------------------------------------------------------------------------


class _FakeDefaults:
    """Mutable scheduling-defaults provider (the shared reader seam)."""

    def __init__(self) -> None:
        self.lead = 14
        self.window = 0

    def get(self) -> SchedulingDefaults:
        return parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": self.lead,
                    "atRiskWindowDays": self.window,
                }
            )
        )


@pytest.fixture(autouse=True)
def defaults() -> Iterator[_FakeDefaults]:
    provider = _FakeDefaults()
    set_scheduling_defaults_reader(provider)
    yield provider
    reset_scheduling_defaults_reader()


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2027, 1, 16, tzinfo=UTC)

    def set(self, value: datetime) -> None:
        self.now = value


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fixed = _Clock()
    monkeypatch.setattr(projection, "_now", lambda: fixed.now, raising=False)
    return fixed


# --------------------------------------------------------------------------
# Helpers — order resource, envelopes, SQS records and projection reads
# --------------------------------------------------------------------------


def _product_item(
    item_id: str, relationships: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": item_id}
    if relationships:
        entry["productOrderItemRelationship"] = relationships
    return entry


def _order(
    order_id: str = ORDER_ID,
    *,
    state: str = "acknowledged",
    creation: str | None = "2027-01-15T00:00:00Z",
    requested: str | None = "2027-03-31T00:00:00Z",
    expected: str | None = None,
    items: tuple[tuple[str, list[dict[str, str]]], ...] = (
        ("A", []),
        ("B", [{"id": "A", "relationshipType": "reliesOn"}]),
    ),
) -> dict[str, Any]:
    order = make_order(
        order_id,
        state=state,
        places=[{"code": "site-a", "name": "Site A"}],
        items=[_product_item(item_id, rels) for item_id, rels in items],
        requested_completion_date=requested,
    )
    if creation is not None:
        order["creationDate"] = creation
    if expected is not None:
        order["expectedCompletionDate"] = expected
    return order


def _envelope(
    event_type: str,
    *,
    source: str = "urn:galaxy:orchestration",
    event_id: str | None = None,
    orderid: str | None = ORDER_ID,
    event: dict[str, Any] | None = None,
    correlationid: str = "corr-4-5",
) -> dict[str, Any]:
    """An EventBridge event JSON whose ``detail`` is the CloudEvents envelope."""
    envelope_id = event_id or str(uuid.uuid4())
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": envelope_id,
        "source": source,
        "type": event_type,
        "subject": PLAN_ITEM_ID,
        "datacontenttype": "application/json",
        "correlationid": correlationid,
        "data": {
            "eventId": envelope_id,
            "eventTime": "2027-02-10T00:00:00Z",
            "eventType": event_type.rsplit(".", 1)[-1],
            "correlationId": correlationid,
            "event": event or {},
        },
    }
    if orderid:
        envelope["orderid"] = orderid
    return {"detail": envelope}


def _record(
    body: Any,
    *,
    message_id: str = "m-1",
    attempt: int = 1,
    queue_arn: str | None = ORCHESTRATION_QUEUE,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "messageId": message_id,
        "body": json.dumps(body) if not isinstance(body, str) else body,
        "attributes": {"approximateReceiveCount": str(attempt)},
    }
    if queue_arn is not None:
        record["eventSourceARN"] = queue_arn
    return record


def _plan_item(
    *,
    product_order_item_id: str | None = "A",
    **fields: Any,
) -> dict[str, Any]:
    plan_item: dict[str, Any] = {
        "id": PLAN_ITEM_ID,
        "planId": PLAN_ID,
        "productOrderItemId": product_order_item_id,
    }
    plan_item.update(fields)
    return plan_item


def _date_change_event(event_id: str | None = None, **plan_item: Any) -> dict[str, Any]:
    return _envelope(
        PLAN_ITEM_DATE_CHANGE,
        event_id=event_id,
        event={"planItem": _plan_item(**plan_item)},
    )


def _with_event(event_type: str, event: Any) -> dict[str, Any]:
    """An envelope whose `data.event` is an arbitrary (possibly malformed)
    value — mutated through the `Any`-typed envelope dict."""
    envelope = _envelope(event_type)
    envelope["detail"]["data"]["event"] = event
    return envelope


def _seed_project(
    order_client: Any,
    publisher: Any,
    *,
    order: dict[str, Any] | None = None,
) -> None:
    """Run the accepted-order projection (Flow 1) and clear its events."""
    order_client.orders[ORDER_ID] = order or _order()
    with use_correlation("corr-seed"):
        projection.ensure_project(ORDER_ID)
    publisher.published.clear()


def _fetch_order(order_id: str = ORDER_ID) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_order_by_order_id(conn, order_id)

    order = db.transaction(work, provider=deps.get_provider())
    assert order is not None
    return order


def _fetch_items(order_row_id: str) -> dict[str, dict[str, Any]]:
    def work(conn: Any) -> list[dict[str, Any]]:
        return repository.get_order_items(conn, order_row_id)

    rows = db.transaction(work, provider=deps.get_provider())
    return {str(item["order_item_id"]): item for item in rows}


def _fetch_milestone(order_row_id: str) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_milestone_by_order(conn, order_row_id)

    milestone = db.transaction(work, provider=deps.get_provider())
    assert milestone is not None
    return milestone


def _fetch_site(project_id: str, site_code: str = "site-a") -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_site_by_code(
            conn, customer_project_id=project_id, site_code=site_code
        )

    site = db.transaction(work, provider=deps.get_provider())
    assert site is not None
    return site


def _by_type(published: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [envelope for envelope in published if envelope["type"] == event_type]


def _claims(dedupe: Any) -> set[str]:
    table = dedupe.tables.get("galaxy-event-dedupe")
    return set(table.claims) if table is not None else set()


# ==========================================================================
# 1. Branch selection by the consuming queue's component (advisory A-4)
# ==========================================================================


def test_product_ordering_attribute_value_change_refreshes_committed_date(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """On the existing `component=product-ordering` queue, the date-change
    event runs `refresh_order_dates(orderid)` — committed date and `committed`
    basis on the site service, milestone and site, one event each."""
    _seed_project(order_client, publisher)
    order_client.orders[ORDER_ID] = _order(expected="2027-02-20T00:00:00Z")
    event_id = str(uuid.uuid4())
    envelope = _envelope(
        PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE,
        source="urn:galaxy:product-ordering",
        event_id=event_id,
        event={
            "productOrder": {
                "id": ORDER_ID,
                "expectedCompletionDate": "2027-02-20T00:00:00Z",
                "requestedCompletionDate": "2027-03-31T00:00:00Z",
                "changedFields": ["expectedCompletionDate"],
            }
        },
    )
    response = consumer.handler(
        {"Records": [_record(envelope, queue_arn=PRODUCT_ORDERING_QUEUE)]}, None
    )
    assert response == {"batchItemFailures": []}

    order_row_id = str(_fetch_order()["id"])
    item = _fetch_items(order_row_id)["A"]
    assert item["committed_date"] == COMMITTED
    assert item["sla_basis_date"] == COMMITTED
    assert item["sla_basis_source"] == "committed"
    milestone = _fetch_milestone(order_row_id)
    assert milestone["committed_date"] == COMMITTED
    assert milestone["sla_basis_source"] == "committed"
    site = _fetch_site(str(_fetch_order()["customer_project_id"]))
    assert site["committed_date"] == COMMITTED
    assert site["sla_basis_source"] == "committed"

    assert len(_by_type(publisher.published, SITE_STATE_CHANGE)) == 1
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1
    assert f"project-management#{event_id}" in _claims(dedupe)


def test_orchestration_queue_routes_date_change_to_actual_date_and_recompute(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any, clock: _Clock
) -> None:
    """On the new `project-management-orch` queue, a `PlanItemDateChangeEvent`
    records `actual_date = max(existing, payload.actualDate)` and recomputes
    the order's site services, site and milestone from committed facts."""
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    clock.set(datetime(2027, 2, 10, 12, tzinfo=UTC))
    event_id = str(uuid.uuid4())
    envelope = _envelope(
        PLAN_ITEM_DATE_CHANGE,
        event_id=event_id,
        event={
            "planItem": _plan_item(
                id=PLAN_ITEM_ID,
                planId=PLAN_ID,
                requestedDate="2027-03-31T00:00:00Z",
                committedDate=None,
                forecastDate="2027-02-10T00:00:00Z",
                actualDate="2027-02-10T00:00:00Z",
                slaBasisDate="2027-01-29T00:00:00Z",
                slaBasisSource="leadTimeFallback",
                derivedStatus="complete",
            )
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}

    items = _fetch_items(order_row_id)
    assert items["A"]["actual_date"] == ACTUAL
    assert items["A"]["computed_forecast_date"] == ACTUAL
    assert items["A"]["derived_status"] == "complete"
    # Downstream product B recomputes from A's actual completion (2027-02-10).
    assert items["B"]["actual_date"] is None
    assert items["B"]["computed_forecast_date"] == DEPENDENT_FORECAST
    milestone = _fetch_milestone(order_row_id)
    assert milestone["computed_forecast_date"] == DEPENDENT_FORECAST
    site = _fetch_site(str(_fetch_order()["customer_project_id"]))
    assert site["computed_forecast_date"] == DEPENDENT_FORECAST

    assert len(_by_type(publisher.published, SITE_STATE_CHANGE)) == 1
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1
    assert f"project-management#{event_id}" in _claims(dedupe)


def test_date_change_without_actual_date_recomputes_only(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """A `PlanItemDateChangeEvent` with no `actualDate` records nothing new
    and recomputes: unchanged inputs change nothing and publish nothing."""
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    envelope = _envelope(
        PLAN_ITEM_DATE_CHANGE,
        event={
            "planItem": _plan_item(
                requestedDate="2027-03-31T00:00:00Z",
                forecastDate="2027-02-12T00:00:00Z",
                actualDate=None,
                slaBasisDate="2027-01-29T00:00:00Z",
                slaBasisSource="leadTimeFallback",
                derivedStatus="atRisk",
            )
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert _fetch_items(order_row_id)["A"]["actual_date"] is None
    assert publisher.published == []
    assert len(_claims(dedupe)) == 1


def test_orchestration_event_on_product_ordering_queue_is_permanent_ack(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """A `galaxy.orchestration.*` type on the product-ordering queue is the
    wrong registration: permanent ack with no SQL, no write and no event."""
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    response = consumer.handler(
        {
            "Records": [
                _record(
                    _date_change_event(actualDate="2027-02-10T00:00:00Z"),
                    queue_arn=PRODUCT_ORDERING_QUEUE,
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    assert len(dsql.executed) == executed_before
    assert publisher.published == []
    assert _claims(dedupe) == set()


def test_product_ordering_event_on_orchestration_queue_is_permanent_ack(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """A product-ordering type (source `urn:galaxy:product-ordering`) on the
    orchestration queue fails the source/known-type validation: permanent ack,
    no SQL, no write, no event."""
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    envelope = _envelope(
        PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE,
        source="urn:galaxy:product-ordering",
        event={
            "productOrder": {
                "id": ORDER_ID,
                "expectedCompletionDate": "2027-02-20T00:00:00Z",
                "changedFields": ["expectedCompletionDate"],
            }
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert len(dsql.executed) == executed_before
    assert publisher.published == []
    assert _claims(dedupe) == set()


def test_unknown_or_missing_queue_is_permanent_ack(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """The branch is chosen by the consuming queue's component; an unknown
    queue or a record with no `eventSourceARN` fails closed (advisory A-4)."""
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    for queue_arn in (UNKNOWN_QUEUE, None):
        response = consumer.handler(
            {
                "Records": [
                    _record(
                        _date_change_event(actualDate="2027-02-10T00:00:00Z"),
                        queue_arn=queue_arn,
                    )
                ]
            },
            None,
        )
        assert response == {"batchItemFailures": []}
    assert len(dsql.executed) == executed_before
    assert publisher.published == []
    assert _claims(dedupe) == set()


# ==========================================================================
# 2. Malformed envelopes, unknown types and malformed payloads
# ==========================================================================


@pytest.mark.parametrize(
    ("queue_arn", "body"),
    [
        # Unknown orchestration type.
        (
            ORCHESTRATION_QUEUE,
            _envelope("galaxy.orchestration.SomeUnknownEvent", event={}),
        ),
        # Wrong source on the orchestration queue.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_DATE_CHANGE,
                source="urn:galaxy:product-ordering",
                event={"planItem": _plan_item(actualDate="2027-02-10T00:00:00Z")},
            ),
        ),
        # No event payload / no planItem.
        (
            ORCHESTRATION_QUEUE,
            _envelope(PLAN_ITEM_DATE_CHANGE, event={}),
        ),
        # Missing productOrderItemId (the join key).
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_DATE_CHANGE,
                event={
                    "planItem": {
                        "id": PLAN_ITEM_ID,
                        "planId": PLAN_ID,
                        "actualDate": "2027-02-10T00:00:00Z",
                    }
                },
            ),
        ),
        # Malformed actualDate (not a timestamp).
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_DATE_CHANGE,
                event={"planItem": _plan_item(actualDate="not-a-timestamp")},
            ),
        ),
        # Bare date (no timezone) refused.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_DATE_CHANGE,
                event={"planItem": _plan_item(actualDate="2027-02-10")},
            ),
        ),
        # Plan state change without the plan payload.
        (
            ORCHESTRATION_QUEUE,
            _envelope(PLAN_STATE_CHANGE, event={}),
        ),
        # Plan state change with a non-string state.
        (
            ORCHESTRATION_QUEUE,
            _envelope(PLAN_STATE_CHANGE, event={"orchestrationPlan": {"id": PLAN_ID}}),
        ),
        # Jeopardy raise whose payload does not carry jeopardy = true.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_JEOPARDY_RAISED,
                event={"planItem": _plan_item(jeopardy=False, reason="x")},
            ),
        ),
        # At-risk raise without the boolean atRisk.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_AT_RISK_RAISED,
                event={"planItem": _plan_item(reason="forecast-past-basis")},
            ),
        ),
        # Fallout whose planItem.state is not fallout.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_FALLOUT,
                event={
                    "planItem": _plan_item(state="completed"),
                    "falloutTask": {
                        "id": PLAN_ITEM_ID,
                        "failureReason": "x",
                        "attempts": 1,
                    },
                },
            ),
        ),
        # Fallout without the fallout task.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_FALLOUT,
                event={"planItem": _plan_item(state="fallout")},
            ),
        ),
        # State change payload without a state string.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_STATE_CHANGE,
                event={"planItem": _plan_item()},
            ),
        ),
        # actualDate is not a string value.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_DATE_CHANGE,
                event={"planItem": _plan_item(actualDate=123)},
            ),
        ),
        # Missing orderid extension on the orchestration envelope.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_ITEM_DATE_CHANGE,
                orderid=None,
                event={"planItem": _plan_item(actualDate="2027-02-10T00:00:00Z")},
            ),
        ),
        # data.event is not a JSON object.
        (ORCHESTRATION_QUEUE, _with_event(PLAN_ITEM_DATE_CHANGE, "not-an-object")),
        # Jeopardy reason is not a string.
        (
            ORCHESTRATION_QUEUE,
            _envelope(
                PLAN_JEOPARDY_RAISED,
                event={"planItem": _plan_item(jeopardy=True, reason=123)},
            ),
        ),
        # Malformed EventBridge envelope: no detail.
        (ORCHESTRATION_QUEUE, {"not": "an envelope"}),
        # Malformed body: not JSON at all.
        (ORCHESTRATION_QUEUE, "{not-json"),
    ],
)
def test_malformed_or_unknown_orchestration_event_is_permanent_ack(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    dedupe: Any,
    queue_arn: str,
    body: Any,
) -> None:
    """Malformed envelope, unknown type, wrong source or malformed payload is
    a permanent ack — no SQL, no write, no event, no claim."""
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    response = consumer.handler({"Records": [_record(body, queue_arn=queue_arn)]}, None)
    assert response == {"batchItemFailures": []}
    assert len(dsql.executed) == executed_before
    assert publisher.published == []
    assert _claims(dedupe) == set()


# ==========================================================================
# 3. Mapping by `(orderid, productOrderItemId)`: transient vs permanent
# ==========================================================================


def test_unlinked_order_item_is_transient_batch_item_failure_with_no_partial_write(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """An orchestration `PlanItem*` event arriving before the order's project
    order item is linked is transient: batch item failure, no partial write,
    no claim, no event — and the redelivered copy processes once linked."""
    envelope = _date_change_event(
        event_id=str(uuid.uuid4()), actualDate="2027-02-10T00:00:00Z"
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert set(dsql.tables) == {"identity_customer_assignment"}
    assert publisher.published == []
    assert _claims(dedupe) == set()

    # The order is linked (accepted-order projection) and the same message is
    # redelivered: it now processes, records the actual date and claims once.
    _seed_project(order_client, publisher)
    redelivered = consumer.handler(
        {"Records": [_record(envelope, message_id="m-2")]}, None
    )
    assert redelivered == {"batchItemFailures": []}
    order_row_id = str(_fetch_order()["id"])
    assert _fetch_items(order_row_id)["A"]["actual_date"] == ACTUAL
    assert len(_by_type(publisher.published, SITE_STATE_CHANGE)) == 1
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1
    assert f"project-management#{envelope['detail']['data']['eventId']}" in _claims(
        dedupe
    )


def test_unlinked_order_jeopardy_event_is_transient_with_no_partial_write(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """The jeopardy branch maps by the same pair: an unlinked order is a
    transient batch item failure with no write."""
    envelope = _envelope(
        PLAN_JEOPARDY_RAISED,
        event={"planItem": _plan_item(jeopardy=True, reason="forecast-slippage")},
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert set(dsql.tables) == {"identity_customer_assignment"}
    assert publisher.published == []
    assert _claims(dedupe) == set()


def test_unknown_item_is_permanent_ack(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """The order is linked but the `productOrderItemId` is not projected:
    permanent ack — no SQL write, no event, no claim."""
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    for envelope in (
        _date_change_event(
            product_order_item_id="oi-unknown", actualDate="2027-02-10T00:00:00Z"
        ),
        _envelope(
            PLAN_JEOPARDY_RAISED,
            event={
                "planItem": _plan_item(
                    product_order_item_id="oi-unknown",
                    jeopardy=True,
                    reason="forecast-slippage",
                )
            },
        ),
    ):
        response = consumer.handler({"Records": [_record(envelope)]}, None)
        assert response == {"batchItemFailures": []}
    assert publisher.published == []
    assert _claims(dedupe) == set()
    assert len(dsql.executed) > executed_before  # the lookups ran, nothing wrote
    order_row_id = str(_fetch_order()["id"])
    assert _fetch_items(order_row_id)["A"]["actual_date"] is None
    assert _fetch_items(order_row_id)["A"]["jeopardy"] is False
    assert _fetch_milestone(order_row_id)["jeopardy"] is False


# ==========================================================================
# 4. Redelivery is effect-free (no change, no duplicate event)
# ==========================================================================


def test_redelivered_orchestration_event_changes_nothing_and_duplicates_no_event(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """RC-2: the claim follows the commit; the redelivered copy reprocesses
    idempotently (the projection is a diff) and publishes nothing."""
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    event_id = str(uuid.uuid4())
    envelope = _date_change_event(event_id=event_id, actualDate="2027-02-10T00:00:00Z")
    first = consumer.handler({"Records": [_record(envelope)]}, None)
    assert first == {"batchItemFailures": []}
    assert len(publisher.published) == 2
    publisher.published.clear()

    second = consumer.handler({"Records": [_record(envelope, message_id="m-2")]}, None)
    assert second == {"batchItemFailures": []}
    assert publisher.published == []
    assert _fetch_items(order_row_id)["A"]["actual_date"] == ACTUAL
    assert _claims(dedupe) == {f"project-management#{event_id}"}


def test_redelivered_jeopardy_event_changes_nothing_and_duplicates_no_event(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    event_id = str(uuid.uuid4())
    envelope = _envelope(
        PLAN_JEOPARDY_RAISED,
        event_id=event_id,
        event={"planItem": _plan_item(jeopardy=True, reason="forecast-slippage")},
    )
    first = consumer.handler({"Records": [_record(envelope)]}, None)
    assert first == {"batchItemFailures": []}
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1
    publisher.published.clear()

    second = consumer.handler({"Records": [_record(envelope, message_id="m-2")]}, None)
    assert second == {"batchItemFailures": []}
    assert publisher.published == []
    assert _fetch_items(order_row_id)["A"]["jeopardy"] is True
    assert _claims(dedupe) == {f"project-management#{event_id}"}


# ==========================================================================
# 5. Jeopardy / at-risk / fallout branches and reason normalization
# ==========================================================================


def test_jeopardy_raised_sets_item_jeopardy_and_normalizes_a_600_char_reason(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """A 600-character `reason` is stored capped at 500 through
    `domain._normalize_jeopardy_reason`; the milestone roll-up names only the
    item id and announces the transition once."""
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    envelope = _envelope(
        PLAN_JEOPARDY_RAISED,
        event={
            "planItem": _plan_item(
                jeopardy=True,
                dueDate="2027-03-31T00:00:00Z",
                slaBasisDate="2027-01-29T00:00:00Z",
                reason="x" * 600,
            )
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}

    item = _fetch_items(order_row_id)["A"]
    assert item["jeopardy"] is True
    assert item["jeopardy_reason"] == "x" * 500
    assert len(item["jeopardy_reason"]) == 500
    milestone = _fetch_milestone(order_row_id)
    assert milestone["jeopardy"] is True
    assert milestone["jeopardy_reason"] == "order item A in jeopardy"
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1


def test_jeopardy_reason_control_characters_are_stripped(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    envelope = _envelope(
        PLAN_JEOPARDY_RAISED,
        event={
            "planItem": _plan_item(
                jeopardy=True,
                reason="forecast\x00-slippage\x07\x7f",
            )
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    item = _fetch_items(order_row_id)["A"]
    assert item["jeopardy"] is True
    assert item["jeopardy_reason"] == "forecast-slippage"
    assert all(ord(ch) >= 32 and ord(ch) != 127 for ch in item["jeopardy_reason"])


def test_jeopardy_raised_without_reason_stores_no_reason(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """A raise event whose `reason` is absent stores no reason (normalization
    passes `None` through)."""
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    envelope = _envelope(
        PLAN_JEOPARDY_RAISED,
        event={"planItem": _plan_item(jeopardy=True)},
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    item = _fetch_items(order_row_id)["A"]
    assert item["jeopardy"] is True
    assert item["jeopardy_reason"] is None
    assert _fetch_milestone(order_row_id)["jeopardy"] is True


def test_jeopardy_cleared_clears_item_and_milestone_jeopardy(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    raised = _envelope(
        PLAN_JEOPARDY_RAISED,
        event={"planItem": _plan_item(jeopardy=True, reason="forecast-slippage")},
    )
    consumer.handler({"Records": [_record(raised)]}, None)
    publisher.published.clear()

    cleared = _envelope(
        PLAN_JEOPARDY_CLEARED,
        event={"planItem": _plan_item(jeopardy=False, reason="recovered")},
    )
    response = consumer.handler({"Records": [_record(cleared)]}, None)
    assert response == {"batchItemFailures": []}
    item = _fetch_items(order_row_id)["A"]
    assert item["jeopardy"] is False
    assert item["jeopardy_reason"] is None
    milestone = _fetch_milestone(order_row_id)
    assert milestone["jeopardy"] is False
    assert milestone["jeopardy_reason"] is None
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1


def test_at_risk_events_set_and_clear_item_jeopardy(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    raised = _envelope(
        PLAN_ITEM_AT_RISK_RAISED,
        event={
            "planItem": _plan_item(
                atRisk=True,
                forecastDate="2027-02-25T00:00:00Z",
                slaBasisDate="2027-02-20T00:00:00Z",
                reason="forecast-past-basis",
            )
        },
    )
    response = consumer.handler({"Records": [_record(raised)]}, None)
    assert response == {"batchItemFailures": []}
    item = _fetch_items(order_row_id)["A"]
    assert item["jeopardy"] is True
    assert item["jeopardy_reason"] == "forecast-past-basis"
    milestone = _fetch_milestone(order_row_id)
    assert milestone["jeopardy"] is True
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1
    publisher.published.clear()

    cleared = _envelope(
        PLAN_ITEM_AT_RISK_CLEARED,
        event={
            "planItem": _plan_item(
                atRisk=False,
                forecastDate="2027-02-18T00:00:00Z",
                slaBasisDate="2027-02-20T00:00:00Z",
                reason="committed-date-extended",
            )
        },
    )
    response = consumer.handler({"Records": [_record(cleared)]}, None)
    assert response == {"batchItemFailures": []}
    assert _fetch_items(order_row_id)["A"]["jeopardy"] is False
    assert _fetch_items(order_row_id)["A"]["jeopardy_reason"] is None
    assert _fetch_milestone(order_row_id)["jeopardy"] is False
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1


def test_fallout_event_sets_jeopardy_with_normalized_failure_reason(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    envelope = _envelope(
        PLAN_ITEM_FALLOUT,
        event={
            "planItem": _plan_item(state="fallout"),
            "falloutTask": {
                "id": str(uuid.uuid4()),
                "failureReason": "target\x00rejected" + "y" * 600,
                "failureCode": "target-4xx",
                "attempts": 5,
            },
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    item = _fetch_items(order_row_id)["A"]
    assert item["jeopardy"] is True
    assert item["jeopardy_reason"] == ("targetrejected" + "y" * 600)[:500]
    assert _fetch_milestone(order_row_id)["jeopardy"] is True
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1


# ==========================================================================
# 6. Plan-item state change and plan cancellation
# ==========================================================================


@pytest.mark.parametrize("state", ["completed", "cancelled", "skipped", "compensated"])
def test_plan_item_final_state_recomputes_from_committed_state(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    dedupe: Any,
    clock: _Clock,
    state: str,
) -> None:
    """A final plan-item state recomputes from the committed projection state
    (the payload does not record an actual date and never cancels the order);
    the recompute inside the shared module writes the transitions only."""
    _seed_project(
        order_client, publisher, order=_order(expected="2027-02-20T00:00:00Z")
    )
    order_row_id = str(_fetch_order()["id"])
    # Past the committed SLA basis (2027-02-20): the recompute derives overdue.
    clock.set(datetime(2027, 2, 21, tzinfo=UTC))
    envelope = _envelope(
        PLAN_ITEM_STATE_CHANGE,
        event={"planItem": _plan_item(state=state)},
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}

    item = _fetch_items(order_row_id)["A"]
    assert item["actual_date"] is None  # no actual date comes from a state event
    assert item["state"] == "acknowledged"  # committed projection row untouched
    assert item["derived_status"] == "overdue"
    assert _fetch_order()["order_state"] == "acknowledged"
    assert _fetch_milestone(order_row_id)["derived_status"] == "overdue"
    assert len(_by_type(publisher.published, SITE_STATE_CHANGE)) == 1
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1


@pytest.mark.parametrize(
    "state", ["pending", "running", "waiting", "failed", "fallout"]
)
def test_plan_item_non_final_state_is_noop(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    dedupe: Any,
    state: str,
) -> None:
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    envelope = _envelope(
        PLAN_ITEM_STATE_CHANGE,
        event={"planItem": _plan_item(state=state)},
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert len(dsql.executed) == executed_before
    assert publisher.published == []
    # The processed no-behavior event is still claimed (dedupe + log).
    assert len(_claims(dedupe)) == 1


def test_plan_cancelled_plan_event_refreshes_the_rollup_once(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    """`OrchestrationPlanStateChangeEvent(cancelled)` calls
    `refresh_rollup(orderid)` — items cancelled, derived status `cancelled`,
    one announcement per site and the milestone, then never again."""
    _seed_project(order_client, publisher)
    order_row_id = str(_fetch_order()["id"])
    order_client.orders[ORDER_ID] = _order(state="cancelled")
    envelope = _envelope(
        PLAN_STATE_CHANGE,
        event={
            "orchestrationPlan": {
                "id": PLAN_ID,
                "state": "cancelled",
                "previousState": "active",
                "generation": 1,
            }
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}

    assert _fetch_order()["order_state"] == "cancelled"
    items = _fetch_items(order_row_id)
    assert all(item["state"] == "cancelled" for item in items.values())
    assert all(item["derived_status"] == "cancelled" for item in items.values())
    assert _fetch_milestone(order_row_id)["derived_status"] == "cancelled"
    assert len(_by_type(publisher.published, SITE_STATE_CHANGE)) == 1
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1

    # A later evaluation (past the basis date) changes nothing and publishes
    # nothing — cancellation is announced once and then never again.
    publisher.published.clear()
    with use_correlation("corr-cancel-again"):
        assert projection.refresh_rollup(ORDER_ID) == []
    assert publisher.published == []


@pytest.mark.parametrize("state", ["active", "hold", "completed", "partial", "failed"])
def test_other_plan_states_are_noop(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    dedupe: Any,
    state: str,
) -> None:
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    envelope = _envelope(
        PLAN_STATE_CHANGE,
        event={"orchestrationPlan": {"id": PLAN_ID, "state": state, "generation": 1}},
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert len(dsql.executed) == executed_before
    assert publisher.published == []
    assert len(_claims(dedupe)) == 1


# ==========================================================================
# 7. Legacy non-prefixed jeopardy fallback stays reachable only on the
#    product-ordering queue (the orchestration prefix is handled first)
# ==========================================================================


def test_legacy_signal_on_orchestration_queue_is_permanent_ack(
    order_client: Any, dsql: Any, publisher: Any, dedupe: Any
) -> None:
    _seed_project(order_client, publisher)
    executed_before = len(dsql.executed)
    envelope = _envelope(
        "jeopardy.Signal",
        source="urn:galaxy:product-ordering",
        event={
            "orderId": ORDER_ID,
            "orderItemId": "A",
            "jeopardy": True,
            "reason": "timer",
            "at": "2027-01-16T00:00:00+00:00",
        },
    )
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    assert len(dsql.executed) == executed_before
    assert publisher.published == []
    assert _claims(dedupe) == set()
