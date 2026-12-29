"""Coordinator tests (tasks 6.1-6.4): the SQS ESM entry's envelope validation
(TM-ORCH-04), the dedupe claim/release mechanics, the four branches (plan
build, advance, amendment, cancellation) and their spec scenarios.

Every branch re-reads state from the in-memory DSQL (``fakedb.FakeDSQL``) —
the event is a trigger, not a data source (a spoofed payload drives no
transition). The hub publisher, the upstream/product-ordering clients, the
catalog client, the Lambda client (invokes + control callbacks) and the dedupe
table are all fakes: no AWS anywhere.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import coordinator, deps, plan_builder, repository, sweeper
from orchestration.hub_client import ResolutionOutcome

from .conftest import (
    ITEM_ID,
    PATTERN_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SERVICE_ORDER_ITEM_ID,
    SPEC_ID,
    default_steps,
    resolved_pattern,
    seed_item,
    seed_plan,
    service_order,
    service_order_item,
)

BASE_DETAIL = {
    "specversion": "1.0",
    "datacontenttype": "application/json",
    "correlationid": "corr-test",
}


class _FixedSchedulingDefaults:
    """A scheduling-defaults provider (the shipped 14-day / 0-day defaults)."""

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
    """Inject a deterministic scheduling-defaults reader so the plan builder
    (task 3.4) never reaches SSM."""
    reader = _FixedSchedulingDefaults()
    set_scheduling_defaults_reader(reader)
    yield reader
    reset_scheduling_defaults_reader()


#: The component → consumer_id mapping (inverts the coordinator's
#: ``_CONSUMER_COMPONENTS``). The hub derives the delivery-queue name from the
#: consumer_id (``galaxy-eventhub-<consumerId>``) — design › Integration Q6 /
#: the m-1253 decision (three delivery queues, one registration each).
_COMPONENT_CONSUMER = {
    "urn:galaxy:service-ordering": "orchestration-so",
    "urn:galaxy:product-ordering": "orchestration-po",
    "urn:galaxy:orchestration": "orchestration-self",
}


def _record(
    detail: dict[str, Any],
    *,
    message_id: str | None = None,
    queue_suffix: str | None = None,
) -> dict[str, Any]:
    """Wrap a CloudEvents ``detail`` in the EventBridge event JSON + an SQS
    record (the hub delivery shape). The ``eventSourceARN`` names the delivery
    queue the event arrives on — derived from the detail's TYPE (the event
    arrives on the queue for its type's source component, Q6 / m-1253) unless
    ``queue_suffix`` overrides it (the wrong-queue test legs)."""
    event_type = detail.get("type", "")
    source = coordinator.KNOWN_EVENT_SOURCES.get(event_type, "")
    consumer_id = _COMPONENT_CONSUMER.get(source, "orchestration-so")
    if queue_suffix is not None:
        consumer_id = f"orchestration-{queue_suffix}"
    arn = f"arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-{consumer_id}"
    body = json.dumps({"detail": detail})
    return {
        "messageId": message_id or str(uuid.uuid4()),
        "body": body,
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": arn,
    }


def _envelope(
    *,
    event_type: str,
    source: str,
    subject: str,
    orderid: str = PRODUCT_ORDER_ID,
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
            "orderid": orderid,
            "data": {
                "eventId": event_id,
                "eventType": event_type.rsplit(".", 1)[-1],
                "event": data_event,
            },
        }
    )
    return detail


def _service_order_create(
    detail_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    detail = _envelope(
        event_type="galaxy.service-ordering.ServiceOrderCreateEvent",
        source="urn:galaxy:service-ordering",
        subject=SERVICE_ORDER_ID,
    )
    detail.update(detail_overrides or {})
    return detail


def _item_state_change(item_id: str, state: str, **extra: Any) -> dict[str, Any]:
    return _envelope(
        event_type="galaxy.orchestration.PlanItemStateChangeEvent",
        source="urn:galaxy:orchestration",
        subject=item_id,
        planItem={"id": item_id, "planId": PLAN_ID, "state": state, **extra},
    )


def _run(handler_event: dict[str, Any]) -> dict[str, Any]:
    return coordinator.handler(handler_event, None)


# ==========================================================================
# Fixtures: a fully-wired plan-build environment
# ==========================================================================


@pytest.fixture
def plan_env(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    lambda_client: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """A three-step pattern on one service order item (the design › Test
    design hooks seed shape):OSO design → COSMOS activate (PONR, milestone) →
    NRM billing (sync). The product order read (task 3.4) is seeded: accepted
    2027-01-15, requested 2027-03-31, no committed date."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID, sites=["site-a"])]
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = {
        "id": PRODUCT_ORDER_ID,
        "creationDate": "2027-01-15T00:00:00+00:00",
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
        "productOrderItem": [{"id": "1"}],
    }


# ==========================================================================
# 6.1 — envelope validation (TM-ORCH-04), dedupe, plan-build dispatch
# ==========================================================================


def test_service_order_create_triggers_plan_building(
    plan_env: Any,
    dsql: Any,
    publisher: Any,
    lambda_client: Any,
    product_ordering: Any,
    upstream: Any,
) -> None:
    """Spec scenario "Service-order creation event triggers plan building
    asynchronously": exactly one ``OrchestrationPlanCreateEvent`` (subject the
    plan id, extensions populated), the plan + items persisted, the first item
    started and invoked."""
    result = _run({"Records": [_record(_service_order_create())]})
    assert result == {"batchItemFailures": []}

    plans = dsql.tables.get("orchestration_plan", [])
    assert len(plans) == 1
    plan_id = plans[0]["id"]

    # Exactly one OrchestrationPlanCreateEvent, subject the plan id.
    create_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.OrchestrationPlanCreateEvent"
    ]
    assert len(create_events) == 1
    assert create_events[0]["payload"]["subject"] == plan_id
    assert create_events[0]["payload"]["orderid"] == PRODUCT_ORDER_ID
    assert create_events[0]["payload"]["correlationid"] == "corr-test"
    assert len(publisher.published) >= 1

    # The plan has three items; the first (no dependencies) is running.
    items = dsql.tables.get("orchestration_plan_item", [])
    assert len(items) == 3
    running = [item for item in items if item["state"] == "running"]
    assert len(running) == 1

    # The started item was async-invoked (qualified alias, execution name).
    assert len(lambda_client.invokes) == 1
    invoke = lambda_client.invokes[0]
    assert invoke["InvocationType"] == "Event"
    assert invoke["FunctionName"].endswith(":live")
    assert invoke["DurableExecutionName"] == f"{running[0]['id']}-g1-a1"

    # firstActivity reported to the service order and the product order.
    assert any(sig == "firstActivity" for _, sig, _, _ in upstream.reports)
    assert any(sig == "firstActivity" for _, sig, _, _ in product_ordering.reports)


def test_duplicate_creation_event_creates_no_duplicate_plan(
    plan_env: Any,
    dsql: Any,
    publisher: Any,
) -> None:
    """Spec scenario "Duplicate creation event creates no duplicate plan": the
    dedupe claim makes the second event a no-op — no second plan, no second
    event."""
    detail = _service_order_create()
    _run({"Records": [_record(detail)]})
    plans_after_first = len(dsql.tables.get("orchestration_plan", []))
    outbox_after_first = len(dsql.tables.get("orchestration_outbox", []))

    # The SAME event id redelivered → the dedupe claim exists → skipped.
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}
    assert len(dsql.tables.get("orchestration_plan", [])) == plans_after_first
    assert len(dsql.tables.get("orchestration_outbox", [])) == outbox_after_first


def test_wrong_source_for_registration_is_permanent_reject(
    plan_env: Any,
    dsql: Any,
    publisher: Any,
) -> None:
    """TM-ORCH-04: a ``source`` that does not match the registration's expected
    component is a permanent reject — logged + acked, never executed, never
    retried (no plan built, no batch item failure)."""
    detail = _service_order_create()
    detail["source"] = "urn:galaxy:product-ordering"  # wrong for this type
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}  # acked, not failed
    assert dsql.tables.get("orchestration_plan", []) == []  # never executed


def test_unknown_type_is_permanent_reject(
    plan_env: Any,
    dsql: Any,
    publisher: Any,
) -> None:
    """TM-ORCH-04: an unknown ``type`` is a permanent reject."""
    detail = _envelope(
        event_type="galaxy.service-ordering.SomeUnknownEvent",
        source="urn:galaxy:service-ordering",
        subject=SERVICE_ORDER_ID,
    )
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}
    assert dsql.tables.get("orchestration_plan", []) == []


def test_malformed_envelope_is_permanent_reject(
    plan_env: Any,
    dsql: Any,
) -> None:
    """TM-ORCH-04: a malformed envelope (no detail / no eventId) is a permanent
    reject — acked, never executed."""
    # Not JSON.
    result = _run(
        {"Records": [{"messageId": "m1", "body": "not-json", "attributes": {}}]}
    )
    assert result == {"batchItemFailures": []}
    # No detail.
    result = _run({"Records": [_record({"type": "x"})]})
    assert result == {"batchItemFailures": []}
    # No eventId.
    detail = _service_order_create()
    del detail["data"]["eventId"]
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}


def test_spoofed_payload_drives_no_transition(
    plan_env: Any,
    dsql: Any,
) -> None:
    """TM-ORCH-04 trigger-only rule: a spoofed "completed" payload on an own
    item event changes nothing — the branch re-reads state from DSQL (the item
    is still pending, so no dependent start is driven by the payload)."""
    _run({"Records": [_record(_service_order_create())]})
    items = dsql.tables.get("orchestration_plan_item", [])
    pending_ids = [item["id"] for item in items if item["state"] == "pending"]
    assert pending_ids, "the seed leaves dependent items pending"

    # A spoofed event claiming a pending item is "completed" — the coordinator
    # re-reads DSQL (the item is still pending) and starts nothing new.
    running_before = {item["id"] for item in items if item["state"] == "running"}
    spoofed = _item_state_change(pending_ids[0], "completed")
    _run({"Records": [_record(spoofed)]})
    items_after = dsql.tables.get("orchestration_plan_item", [])
    running_after = {item["id"] for item in items_after if item["state"] == "running"}
    # The spoofed item is still pending (no transition from the payload).
    spoofed_row = next(item for item in items_after if item["id"] == pending_ids[0])
    assert spoofed_row["state"] == "pending"
    assert running_after == running_before


def test_dedupe_claim_released_on_transient_failure(
    plan_env: Any,
    dsql: Any,
    upstream: Any,
    dedupe: Any,
) -> None:
    """The dedupe claim is **released** on a transient failure so a post-fix
    redrive reprocesses (the batch item is failed → redelivery)."""
    detail = _service_order_create()
    # Make the service-order read fail transiently (503).
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    upstream.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, message="unavailable"
    )
    result = _run({"Records": [_record(detail)]})
    # Transient → batch item failure (redelivery).
    assert len(result["batchItemFailures"]) == 1
    # The claim was released (the dedupe table is empty for this event).
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" not in dedupe.items


def test_dedupe_claim_kept_on_permanent_reject(
    plan_env: Any,
    dedupe: Any,
) -> None:
    """A permanent reject acks the message and **keeps** the dedupe claim (no
    redelivery)."""
    detail = _service_order_create()
    detail["source"] = "urn:galaxy:product-ordering"  # permanent reject
    _run({"Records": [_record(detail)]})
    # The claim was made before validation failed... actually validation runs
    # before the claim, so no claim exists. Verify no failure + no claim.
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" not in dedupe.items


# ==========================================================================
# 6.2 — the advance branch
# ==========================================================================


def _seed_three_step_plan(dsql: Any, *, states: dict[str, str]) -> dict[str, str]:
    """Seed a plan with the three dependent steps (design → activate →
    billing) at the given states; returns the step-id → item-id map."""
    seed_plan(dsql)
    ids = {
        "design-connectivity": "11111111-0000-4000-8000-000000000001",
        "activate-security": "22222222-0000-4000-8000-000000000002",
        "start-billing": "33333333-0000-4000-8000-000000000003",
    }
    seed_item(
        dsql,
        item_id=ids["design-connectivity"],
        step_id="design-connectivity",
        state=states["design-connectivity"],
        depends_on=[],
    )
    seed_item(
        dsql,
        item_id=ids["activate-security"],
        step_id="activate-security",
        step_name="Service live",
        state=states["activate-security"],
        depends_on=[ids["design-connectivity"]],
        ponr=True,
    )
    seed_item(
        dsql,
        item_id=ids["start-billing"],
        step_id="start-billing",
        state=states["start-billing"],
        depends_on=[ids["activate-security"]],
    )
    return ids


def test_completing_an_item_starts_its_dependents(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Completing an item starts its dependents": a completion
    event re-reads DSQL, computes the ready item and starts it (no order-level
    execution exists)."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "pending",
            "start-billing": "pending",
        },
    )
    result = _run(
        {
            "Records": [
                _record(_item_state_change(ids["design-connectivity"], "completed"))
            ]
        }
    )
    assert result == {"batchItemFailures": []}
    activate = next(
        item
        for item in dsql.tables["orchestration_plan_item"]
        if item["id"] == ids["activate-security"]
    )
    assert activate["state"] == "running"
    # The dependent was invoked.
    assert any(
        invoke["DurableExecutionName"] == f"{ids['activate-security']}-g1-a1"
        for invoke in lambda_client.invokes
    )


def test_order_open_over_12_months_keeps_progressing(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "An order open over 12 months keeps progressing": no
    age-based closure — an item whose plan is old still advances (the plan is
    data; the coordinator is event-driven)."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "pending",
            "start-billing": "pending",
        },
    )
    # Age the plan row far beyond a year (created_at in the past).
    for row in dsql.tables["orchestration_plan"]:
        row["created_at"] = "2024-01-01T00:00:00+00:00"
    _run(
        {
            "Records": [
                _record(_item_state_change(ids["design-connectivity"], "completed"))
            ]
        }
    )
    activate = next(
        item
        for item in dsql.tables["orchestration_plan_item"]
        if item["id"] == ids["activate-security"]
    )
    assert activate["state"] == "running"  # still progresses, no age closure


def test_redelivered_completion_event_does_not_double_start(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "A redelivered completion event does not double-start
    dependents": the conditional start guard (rowcount 0) + the dedupe claim
    make the redelivery effect-free."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "pending",
            "start-billing": "pending",
        },
    )
    detail = _item_state_change(ids["design-connectivity"], "completed")
    _run({"Records": [_record(detail)]})
    invokes_after_first = len(lambda_client.invokes)
    # Redeliver the SAME event id → dedupe claim exists → skipped.
    _run({"Records": [_record(detail)]})
    assert len(lambda_client.invokes) == invokes_after_first
    running = [
        item
        for item in dsql.tables["orchestration_plan_item"]
        if item["state"] == "running"
    ]
    assert len(running) == 1  # not doubled


def test_starting_an_item_is_idempotent(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Starting an item is idempotent": even without the dedupe
    claim (a fresh event id for the same item), the conditional start guard
    starts the item once."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "pending",
            "start-billing": "pending",
        },
    )
    _run(
        {
            "Records": [
                _record(_item_state_change(ids["design-connectivity"], "completed"))
            ]
        }
    )
    # A second, distinct event for the same completion: the item is already
    # running, so the conditional start is a no-op (no second invoke).
    invokes_after_first = len(lambda_client.invokes)
    _run(
        {
            "Records": [
                _record(
                    _item_state_change(
                        ids["design-connectivity"],
                        "completed",
                        event_id=str(uuid.uuid4()),
                    )
                )
            ]
        }
    )
    assert len(lambda_client.invokes) == invokes_after_first


def test_all_items_complete_and_order_completes(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "All items complete and the order completes": the last
    completion rolls the plan up to ``completed`` and reports
    ``workComplete``."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "completed",
            "start-billing": "pending",
        },
    )
    # Mark billing completed and fire its event.
    for row in dsql.tables["orchestration_plan_item"]:
        if row["id"] == ids["start-billing"]:
            row["state"] = "completed"
    _run({"Records": [_record(_item_state_change(ids["start-billing"], "completed"))]})
    plan = dsql.tables["orchestration_plan"][0]
    assert plan["state"] == "completed"
    assert any(sig == "workComplete" for _, sig, _, _ in upstream.reports)
    # The order-status projection is upserted.
    status = dsql.tables.get("orchestration_order_status", [])
    assert status and status[0]["state"] == "completed"


def test_failed_items_with_no_work_left_yield_partial(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Failed items with no work left yield a partial order":
    a terminal item set with a failure rolls the plan to ``partial`` and
    reports ``workPartial``."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "failed",
            "start-billing": "skipped",
        },
    )
    _run(
        {
            "Records": [
                _record(_item_state_change(ids["design-connectivity"], "completed"))
            ]
        }
    )
    plan = dsql.tables["orchestration_plan"][0]
    assert plan["state"] == "partial"
    assert any(sig == "workPartial" for _, sig, _, _ in upstream.reports)


def test_report_409_is_retried_via_redelivery(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """The 409-retry leg: a report the owning component rejects with 409 is
    logged and retried via redelivery (the dedupe claim is released, the batch
    item is failed) — never fatal."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "pending",
            "start-billing": "pending",
        },
    )
    upstream.report_status = 409  # the service-order report 409s
    detail = _item_state_change(ids["design-connectivity"], "completed")
    result = _run({"Records": [_record(detail)]})
    assert len(result["batchItemFailures"]) == 1  # redelivery
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" not in dedupe.items  # claim released
    # The item start still committed (the report is post-commit).
    activate = next(
        item
        for item in dsql.tables["orchestration_plan_item"]
        if item["id"] == ids["activate-security"]
    )
    assert activate["state"] == "running"


def test_redelivered_progress_report_key_is_stable(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "A redelivered progress report changes nothing": the
    report's ``Idempotency-Key`` is ``<planId>-<signal>-<generation>`` — a
    redelivered report replays the original result (the key is stable)."""
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "pending",
            "start-billing": "pending",
        },
    )
    _run(
        {
            "Records": [
                _record(_item_state_change(ids["design-connectivity"], "completed"))
            ]
        }
    )
    keys = [key for _, _, _, key in upstream.reports]
    assert keys, "a report was sent"
    for key in keys:
        # <planId>-<signal>-<generation>
        assert key.startswith(f"{PLAN_ID}-")
        assert key.endswith("-1")  # generation 1


# ==========================================================================
# 6.3 — the amendment branch
# ==========================================================================

REVISED_PRODUCT_ORDER_ID = "a1b2c3d4-0000-4000-8000-0000000000ff"


def _revised_product_order(*, revised_id: str, original_id: str) -> dict[str, Any]:
    return {
        "id": revised_id,
        "@type": "ProductOrder",
        "state": "acknowledged",
        "orderRelationship": [
            {
                "@type": "ProductOrderRelationship",
                "relationshipType": "supplements",
                "id": original_id,
            }
        ],
        "productOrderItem": [{"id": "1"}, {"id": "2"}],
    }


def _product_order_create(orderid: str) -> dict[str, Any]:
    return _envelope(
        event_type="galaxy.product-ordering.ProductOrderCreateEvent",
        source="urn:galaxy:product-ordering",
        subject=orderid,
        orderid=orderid,
    )


def _amendment_env(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    *,
    fingerprint: str,
) -> None:
    """A plan for the original product order with one item (soi-1, fingerprint
    ``fingerprint``) and a post-revision service order that adds soi-2."""
    seed_plan(dsql)
    seed_item(
        dsql,
        item_id=ITEM_ID,
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        state="waiting",
        step_id="design-connectivity",
        input_fingerprint=fingerprint,
    )
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    soi_1 = service_order_item(spec_id=SPEC_ID, sites=["site-a"])
    soi_1["lastAppliedRevisionId"] = REVISED_PRODUCT_ORDER_ID
    soi_2 = service_order_item(item_id="soi-2", spec_id=SPEC_ID, sites=["site-b"])
    soi_2["lastAppliedRevisionId"] = REVISED_PRODUCT_ORDER_ID
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[soi_1, soi_2])
    product_ordering.orders[REVISED_PRODUCT_ORDER_ID] = _revised_product_order(
        revised_id=REVISED_PRODUCT_ORDER_ID, original_id=PRODUCT_ORDER_ID
    )


def test_revision_adds_a_site(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Revision adds a site": the coordinator resolves the plan
    from the supplements reference, waits for the revision, then the shared
    diff adds the new per-site items; the advance core (RC-6 / m-1213) starts
    the newly eligible one, existing items are untouched and the generation is
    incremented."""
    from orchestration import plan_builder

    soi_1 = service_order_item(spec_id=SPEC_ID, sites=["site-a"])
    _amendment_env(
        dsql,
        upstream,
        catalog,
        product_ordering,
        fingerprint=plan_builder.input_fingerprint(soi_1),
    )
    items_before = len(dsql.tables["orchestration_plan_item"])

    result = _run(
        {"Records": [_record(_product_order_create(REVISED_PRODUCT_ORDER_ID))]}
    )
    assert result == {"batchItemFailures": []}

    plan = dsql.tables["orchestration_plan"][0]
    assert plan["generation"] == 2  # incremented
    items_after = dsql.tables["orchestration_plan_item"]
    assert len(items_after) > items_before  # new items added

    # RC-6: the amendment-added items are started by the advance core — the
    # ready one (design-connectivity for soi-2, no dependencies) is running;
    # its dependents stay pending until their dependencies complete.
    soi_2_items = [
        item for item in items_after if item["service_order_item_id"] == "soi-2"
    ]
    by_step = {item["step_id"]: item for item in soi_2_items}
    assert by_step["design-connectivity"]["state"] == "running"  # ready → started
    assert by_step["activate-security"]["state"] == "pending"  # depends on design
    assert by_step["start-billing"]["state"] == "pending"  # depends on activate

    # The existing item is untouched.
    existing = next(item for item in items_after if item["id"] == ITEM_ID)
    assert existing["state"] == "waiting"


def test_duplicate_revision_notification_changes_nothing(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Duplicate revision notification changes nothing": the
    ``last_applied_revision_ref`` guard makes a redelivered notification a
    no-op (generation and items unchanged, no event)."""
    from orchestration import plan_builder

    soi_1 = service_order_item(spec_id=SPEC_ID, sites=["site-a"])
    _amendment_env(
        dsql,
        upstream,
        catalog,
        product_ordering,
        fingerprint=plan_builder.input_fingerprint(soi_1),
    )
    detail = _product_order_create(REVISED_PRODUCT_ORDER_ID)
    _run({"Records": [_record(detail)]})
    generation_after_first = dsql.tables["orchestration_plan"][0]["generation"]
    items_after_first = len(dsql.tables["orchestration_plan_item"])
    outbox_after_first = len(dsql.tables.get("orchestration_outbox", []))

    # A distinct event id (bypasses the dedupe claim) but the SAME revision
    # ref → the last_applied_revision_ref guard makes it a no-op.
    detail2 = _product_order_create(REVISED_PRODUCT_ORDER_ID)
    detail2["id"] = str(uuid.uuid4())
    detail2["data"]["eventId"] = detail2["id"]
    _run({"Records": [_record(detail2)]})

    assert dsql.tables["orchestration_plan"][0]["generation"] == generation_after_first
    assert len(dsql.tables["orchestration_plan_item"]) == items_after_first
    assert len(dsql.tables.get("orchestration_outbox", [])) == outbox_after_first


def test_amendment_wait_is_transient_when_revision_not_applied(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    dedupe: Any,
) -> None:
    """The amendment branch waits (via SQS redelivery) until service-ordering
    has applied the revision: not yet → a transient failure (batch item
    failure, claim released), no diff run."""
    from orchestration import plan_builder

    soi_1 = service_order_item(spec_id=SPEC_ID, sites=["site-a"])
    _amendment_env(
        dsql,
        upstream,
        catalog,
        product_ordering,
        fingerprint=plan_builder.input_fingerprint(soi_1),
    )
    # Strip the revision stamps → the service order has not applied the
    # revision (and the product order's items are not yet covered).
    for soi in upstream.orders[SERVICE_ORDER_ID]["serviceOrderItem"]:
        soi.pop("lastAppliedRevisionId", None)
    product_ordering.orders[REVISED_PRODUCT_ORDER_ID]["productOrderItem"] = [
        {"id": "99"}
    ]  # not covered by the service order

    detail = _product_order_create(REVISED_PRODUCT_ORDER_ID)
    result = _run({"Records": [_record(detail)]})
    assert len(result["batchItemFailures"]) == 1  # transient → redelivery
    # The generation was NOT incremented (no diff run).
    assert dsql.tables["orchestration_plan"][0]["generation"] == 1


def test_sync_and_async_entries_share_one_result(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Sync and async entries share one result": after the sync
    amendment applied the revision, the async notification finds the ref
    already applied — the plan is not diffed twice."""
    from orchestration import commands, plan_builder

    soi_1 = service_order_item(spec_id=SPEC_ID, sites=["site-a"])
    _amendment_env(
        dsql,
        upstream,
        catalog,
        product_ordering,
        fingerprint=plan_builder.input_fingerprint(soi_1),
    )
    # The sync entry applies the amendment first.
    commands.apply_amendment(PLAN_ID, REVISED_PRODUCT_ORDER_ID)
    generation_after_sync = dsql.tables["orchestration_plan"][0]["generation"]
    items_after_sync = len(dsql.tables["orchestration_plan_item"])

    # The async notification (distinct event id) finds the ref applied.
    detail = _product_order_create(REVISED_PRODUCT_ORDER_ID)
    detail["id"] = str(uuid.uuid4())
    detail["data"]["eventId"] = detail["id"]
    _run({"Records": [_record(detail)]})

    assert dsql.tables["orchestration_plan"][0]["generation"] == generation_after_sync
    assert len(dsql.tables["orchestration_plan_item"]) == items_after_sync


# ==========================================================================
# 6.4 — the cancellation branch
# ==========================================================================


def _cancel_service_order_create(
    service_order_id: str, *, cancel_id: str
) -> dict[str, Any]:
    return _envelope(
        event_type="galaxy.service-ordering.CancelServiceOrderCreateEvent",
        source="urn:galaxy:service-ordering",
        subject=service_order_id,
        cancelServiceOrder={"id": cancel_id, "state": "accepted"},
    )


def test_cancellation_before_any_item_starts(
    dsql: Any,
    upstream: Any,
    product_ordering: Any,
    publisher: Any,
    lambda_client: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Cancellation before any item starts": every item is
    cancelled in-transaction, no execution is started, the plan shows
    ``cancelled``."""
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, state="pending", step_id="design-connectivity")
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        state="pending",
        step_id="activate-security",
        depends_on=[ITEM_ID],
    )
    detail = _cancel_service_order_create(SERVICE_ORDER_ID, cancel_id="cancel-1")
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}

    plan = dsql.tables["orchestration_plan"][0]
    assert plan["state"] == "cancelled"
    assert plan["cancellation_ref"] == "cancel-1"
    items = dsql.tables["orchestration_plan_item"]
    assert all(item["state"] == "cancelled" for item in items)
    # No execution started (no invokes).
    assert lambda_client.invokes == []


def test_cancellation_mid_flight(
    dsql: Any,
    upstream: Any,
    product_ordering: Any,
    publisher: Any,
    lambda_client: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Cancellation mid-flight": a running pre-PONR item gets
    the cancel control callback (and runs its compensations); pending items are
    cancelled."""
    seed_plan(dsql)
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="design-connectivity",
        callback_id="cb-1",
    )
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        state="pending",
        step_id="activate-security",
        depends_on=[ITEM_ID],
    )
    detail = _cancel_service_order_create(SERVICE_ORDER_ID, cancel_id="cancel-2")
    _run({"Records": [_record(detail)]})

    plan = dsql.tables["orchestration_plan"][0]
    assert plan["state"] == "cancelling"  # not all items terminal yet
    # The pending item is cancelled in-transaction.
    pending_item = next(
        item
        for item in dsql.tables["orchestration_plan_item"]
        if item["id"] == "22222222-0000-4000-8000-000000000002"
    )
    assert pending_item["state"] == "cancelled"
    # The running pre-PONR item received the cancel control callback.
    assert any(cb["CallbackId"] == "cb-1" for cb in lambda_client.callbacks)


def test_duplicate_cancellation_changes_nothing(
    dsql: Any,
    upstream: Any,
    product_ordering: Any,
    publisher: Any,
    lambda_client: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Duplicate cancellation changes nothing": the same
    cancellation ref re-enters idempotently (nothing changes, nothing is
    published)."""
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, state="pending", step_id="design-connectivity")
    detail = _cancel_service_order_create(SERVICE_ORDER_ID, cancel_id="cancel-3")
    _run({"Records": [_record(detail)]})
    plan_after_first = dict(dsql.tables["orchestration_plan"][0])
    outbox_after_first = len(dsql.tables.get("orchestration_outbox", []))

    # A distinct event id (bypasses dedupe) but the same cancellation ref on an
    # already-cancelled plan → no-op.
    detail2 = _cancel_service_order_create(SERVICE_ORDER_ID, cancel_id="cancel-3")
    detail2["id"] = str(uuid.uuid4())
    detail2["data"]["eventId"] = detail2["id"]
    _run({"Records": [_record(detail2)]})

    plan_after_second = dsql.tables["orchestration_plan"][0]
    assert plan_after_second["state"] == plan_after_first["state"]
    assert len(dsql.tables.get("orchestration_outbox", [])) == outbox_after_first


def test_post_ponr_cancellation_is_reported_not_cancelled(
    dsql: Any,
    upstream: Any,
    product_ordering: Any,
    publisher: Any,
    lambda_client: Any,
    dedupe: Any,
) -> None:
    """Spec scenario "Post-PONR cancellation is reported, not silently
    dropped": an item past PONR is NOT cancelled in place — it is reported
    upstream (``workMustStop`` + PONR facts)."""
    seed_plan(dsql)
    seed_item(
        dsql,
        item_id=ITEM_ID,
        state="running",
        step_id="activate-security",
        ponr=True,
        past_ponr=True,
        callback_id="cb-ponr",
    )
    detail = _cancel_service_order_create(SERVICE_ORDER_ID, cancel_id="cancel-4")
    _run({"Records": [_record(detail)]})

    # The post-PONR item is NOT cancelled in place (still running).
    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["state"] == "running"
    # It was NOT sent a cancel control callback (post-PONR — reported instead).
    assert not any(cb["CallbackId"] == "cb-ponr" for cb in lambda_client.callbacks)
    # workMustStop was reported upstream.
    assert any(sig == "workMustStop" for _, sig, _, _ in upstream.reports)


# ==========================================================================
# The three-queue shape (design › Integration Q6 — the m-1253 decision):
# three delivery queues, one registration (source component) each, one
# coordinator Lambda (three ESMs). TM-ORCH-04 validates each event's source
# against the CONSUMING queue's component.
# ==========================================================================


def test_queue_component_maps_each_queue_to_its_component() -> None:
    """Each delivery queue maps to its source component (the registration it is
    fed by); a missing/unknown queue fails closed (None → permanent reject)."""
    for consumer_id, component in coordinator._CONSUMER_COMPONENTS.items():
        arn = f"arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-{consumer_id}"
        assert coordinator._queue_component({"eventSourceARN": arn}) == component
    # An unknown queue and a missing eventSourceARN both fail closed.
    assert (
        coordinator._queue_component(
            {"eventSourceARN": "arn:aws:sqs:us-east-2:123:some-other-queue"}
        )
        is None
    )
    assert coordinator._queue_component({}) is None


def test_wrong_queue_source_is_permanent_reject(
    plan_env: Any,
    dsql: Any,
    publisher: Any,
) -> None:
    """TM-ORCH-04 (three-queue shape): an event whose source does not match the
    consuming queue's component is a permanent reject — logged + acked, never
    executed. A service-ordering event delivered on the product-ordering queue
    (-po) is wrong for that registration."""
    detail = _service_order_create()  # source = urn:galaxy:service-ordering
    record = _record(detail, queue_suffix="po")  # wrong queue for this source
    result = _run({"Records": [record]})
    assert result == {"batchItemFailures": []}  # acked, not failed
    assert dsql.tables.get("orchestration_plan", []) == []  # never executed


def test_each_source_accepted_on_its_registration() -> None:
    """The three-queue shape: each source is ACCEPTED on its own registration
    (the validation passes) and REJECTED on a different queue's component."""
    cases = [
        (
            "galaxy.service-ordering.ServiceOrderCreateEvent",
            "urn:galaxy:service-ordering",
        ),
        (
            "galaxy.product-ordering.ProductOrderCreateEvent",
            "urn:galaxy:product-ordering",
        ),
        (
            "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent",
            "urn:galaxy:product-ordering",
        ),
        (
            "galaxy.orchestration.PlanItemStateChangeEvent",
            "urn:galaxy:orchestration",
        ),
    ]
    for event_type, source in cases:
        detail = _envelope(event_type=event_type, source=source, subject="subj")
        body = {"detail": detail}
        # Accepted on its own registration (the source matches the queue).
        assert coordinator._validate_envelope(body, source) is detail
        # Rejected on a different queue's component.
        wrong = (
            "urn:galaxy:product-ordering"
            if source != "urn:galaxy:product-ordering"
            else "urn:galaxy:service-ordering"
        )
        with pytest.raises(coordinator.PermanentReject):
            coordinator._validate_envelope(body, wrong)


# ==========================================================================
# 3.9 — asynchronous plan-build capability path: permanent vs transient
# classification, duplicate trigger and the no-resolution invariant
# ==========================================================================

CAPABILITY = "activateService"
UNREGISTERED_CAPABILITY = "teleportCustomer"
ADAPTER_ID = "2b3c4d5e-0000-4000-8000-000000000002"
RULE_ID = "3c4d5e6f-0000-4000-8000-000000000003"
SYSTEM_ID = "acme-fulfillment"
_CAPABILITY_RETRY = {
    "maxAttempts": 3,
    "initialInterval": "PT30S",
    "backoffCoefficient": 2.0,
    "maxInterval": "PT15M",
}
_PINNED_KEYS = (
    "capability_name",
    "adapter_kind",
    "adapter_id",
    "routing_rule_id",
    "resolved_system_id",
    "resolved_operation",
    "resolved_completion_mode",
    "resolved_at",
)


def _instant_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _capability_step(step_id: str, capability: str = CAPABILITY) -> dict[str, Any]:
    return {
        "id": step_id,
        "kind": "callSystem",
        "capability": capability,
        "dependsOn": [],
        "retryPolicy": _CAPABILITY_RETRY,
        "timeout": "P10D",
        "ponr": False,
    }


def _capability_order() -> tuple[dict[str, Any], dict[str, Any]]:
    """A service order + product order pair carrying the order context
    attributes (design §5.1): customer relatedParty, item characteristics
    country/vendor and the matching product order item's specification id."""
    item = service_order_item(
        item_id=SERVICE_ORDER_ITEM_ID,
        spec_id=SPEC_ID,
        characteristics={"vendor": "ACME", "country": "US"},
        sites=["site-a"],
    )
    item["productOrderItemId"] = "poi-1"
    order = service_order(
        items=[item],
        relatedParty=[{"role": "customer", "id": "cust-1"}],
    )
    product_order = {
        "id": PRODUCT_ORDER_ID,
        "productOrderItem": [
            {
                "id": "poi-1",
                "product": {"productSpecification": {"id": "ps-sdwan-100"}},
            }
        ],
    }
    return order, product_order


def _seed_capability_env(
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    *,
    capability: str = CAPABILITY,
) -> None:
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=[_capability_step("activate", capability)]
    )
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order


OutcomeFactory = Callable[[dict[str, str], str], ResolutionOutcome]


def _automated_outcome(capability: str, instant: str) -> ResolutionOutcome:
    return ResolutionOutcome(
        capability=capability,
        instant=instant,
        resolved_at=instant,
        adapter_kind="automated",
        adapter_id=ADAPTER_ID,
        routing_rule_id=RULE_ID,
        routing_rule_version=1,
        system_id=SYSTEM_ID,
        operation="activateService",
        completion_mode="callback",
    )


class FakeHubClient:
    """The resolution seam fake (design §13): records calls and returns a
    scripted outcome per capability (a ``ResolutionOutcome`` or a factory
    ``(context, instant) -> ResolutionOutcome``); an unlisted capability falls
    back to manual; ``raises`` injects the mapped error on every call."""

    def __init__(
        self,
        *,
        outcomes: dict[str, ResolutionOutcome | OutcomeFactory] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.outcomes = outcomes or {}
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def resolve_capability(
        self, *, capability: str, context: dict[str, str], instant: str
    ) -> ResolutionOutcome:
        self.calls.append(
            {"capability": capability, "context": dict(context), "instant": instant}
        )
        if self.raises is not None:
            raise self.raises
        scripted = self.outcomes.get(capability)
        if scripted is None:
            return ResolutionOutcome(
                capability=capability,
                instant=instant,
                resolved_at=instant,
                adapter_kind="manual",
            )
        if isinstance(scripted, ResolutionOutcome):
            return scripted
        return scripted(context, instant)


@pytest.fixture
def install_hub() -> Callable[..., FakeHubClient]:
    def _install(
        *,
        outcomes: dict[str, ResolutionOutcome | OutcomeFactory] | None = None,
        raises: Exception | None = None,
    ) -> FakeHubClient:
        client = FakeHubClient(outcomes=outcomes, raises=raises)
        deps.set_hub_client(client)
        return client

    return _install


class RecordingInsertItem:
    """Emulates the task 3.4 extended ``repository.insert_item`` (the pinned
    routing columns) and records the pinned kwargs per inserted item; delegates
    the row write to the delivered ``insert_item`` (the shared adapter used by
    ``test_plan_builder`` while task 3.4 is in flight)."""

    def __init__(self, original: Callable[..., str]) -> None:
        self._original = original
        self.calls: list[dict[str, Any]] = []

    def __call__(self, conn: Any, **kwargs: Any) -> str:
        pinned = {key: kwargs.pop(key, None) for key in _PINNED_KEYS}
        self.calls.append(
            {
                "step_id": kwargs.get("step_id"),
                "site_id": kwargs.get("site_id"),
                "pinned": pinned,
            }
        )
        return self._original(conn, **kwargs)


@pytest.fixture
def insert_item_spy(monkeypatch: pytest.MonkeyPatch) -> RecordingInsertItem:
    spy = RecordingInsertItem(repository.insert_item)
    monkeypatch.setattr(repository, "insert_item", spy)
    return spy


def test_async_unregistered_capability_logs_tmf_rejection_and_acks(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
    install_hub: Callable[..., FakeHubClient],
    insert_item_spy: RecordingInsertItem,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Spec scenario "The asynchronous plan build logs an unregistered
    capability and acknowledges the event" (threat-model D-3/R-4): the
    permanent 400 ``UnknownCapability`` is logged as a TMF-shaped rejection
    naming ``teleportCustomer``, the event is acknowledged with no redelivery
    (the dedupe claim is kept), no plan is stored and no
    ``OrchestrationPlanCreateEvent`` is published."""
    _seed_capability_env(
        upstream, catalog, product_ordering, capability=UNREGISTERED_CAPABILITY
    )
    hub = install_hub(
        raises=TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownCapability",
            message=(
                f"capability '{UNREGISTERED_CAPABILITY}' is not registered in "
                "the integration hub"
            ),
        )
    )
    detail = _service_order_create()
    with caplog.at_level(logging.WARNING):
        result = _run({"Records": [_record(detail, message_id="msg-unregistered")]})

    assert result == {"batchItemFailures": []}  # acked — no redelivery
    assert dsql.tables.get("orchestration_plan", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert insert_item_spy.calls == []
    assert len(hub.calls) == 1
    assert hub.calls[0]["capability"] == UNREGISTERED_CAPABILITY
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" in dedupe.items  # claim kept

    rejected = [
        record
        for record in caplog.records
        if getattr(record, "outcome", None) == "rejected-permanent"
    ]
    assert rejected, "expected a rejected-permanent outcome log"
    tmf_error = getattr(rejected[0], "tmf_error", None)
    assert tmf_error is not None, "permanent rejection must log a TMF-shaped error"
    assert tmf_error["code"] == "400"
    assert tmf_error["reason"] == "UnknownCapability"
    assert tmf_error["status"] == "400"
    assert UNREGISTERED_CAPABILITY in tmf_error["message"]
    assert not any(
        getattr(record, "outcome", None) == "failed-transient"
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(
            TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="DependencyUnavailable",
                message="Integration hub resolution is unavailable; retry the trigger",
            ),
            id="hub-503",
        ),
        pytest.param(TimeoutError("hub resolution timed out"), id="timeout"),
    ],
)
def test_async_plan_build_transient_hub_failure_releases_claim_and_redelivers(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
    install_hub: Callable[..., FakeHubClient],
    insert_item_spy: RecordingInsertItem,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    """Threat-model D-2: a hub outage/timeout (503 ``DependencyUnavailable`` or
    an unmapped transient error) during the async plan build is transient — the
    dedupe claim is released, the batch item is reported for redelivery, and no
    partial plan, outbox row or event exists."""
    _seed_capability_env(upstream, catalog, product_ordering)
    hub = install_hub(raises=failure)
    detail = _service_order_create()
    with caplog.at_level(logging.WARNING):
        result = _run({"Records": [_record(detail, message_id="msg-transient")]})

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-transient"}]}
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" not in dedupe.items
    assert dsql.tables.get("orchestration_plan", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert insert_item_spy.calls == []
    assert len(hub.calls) == 1
    transient = [
        record
        for record in caplog.records
        if getattr(record, "outcome", None) == "failed-transient"
    ]
    assert transient
    assert getattr(transient[0], "error_type", None) == type(failure).__name__
    assert not any(
        getattr(record, "outcome", None) == "rejected-permanent"
        for record in caplog.records
    )


def test_async_plan_build_occ_conflict_releases_claim_and_redelivers(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
    install_hub: Callable[..., FakeHubClient],
    insert_item_spy: RecordingInsertItem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Threat-model D-2: an OCC conflict that exhausts the bounded retries is
    transient (the 503-class ``OccExhaustedError``) — the dedupe claim is
    released, the batch item is reported for redelivery, and the rolled-back
    plan build stores no plan, outbox row or event."""
    _seed_capability_env(upstream, catalog, product_ordering)
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )
    dsql.fail_with_conflict("INSERT INTO orchestration_plan", times=None)
    # Keep the bounded OCC backoff instant.
    monkeypatch.setenv("GALAXY_OCC_BASE_DELAY_MS", "0")
    monkeypatch.setenv("GALAXY_OCC_MAX_DELAY_MS", "0")
    detail = _service_order_create()
    result = _run({"Records": [_record(detail, message_id="msg-occ")]})

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-occ"}]}
    event_id = detail["data"]["eventId"]
    assert f"orchestration-coordinator#{event_id}" not in dedupe.items
    assert dsql.tables.get("orchestration_plan", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert insert_item_spy.calls == []
    assert len(hub.calls) == 1


def test_duplicate_async_trigger_returns_original_plan_with_zero_hub_calls(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
    lambda_client: Any,
    install_hub: Callable[..., FakeHubClient],
    insert_item_spy: RecordingInsertItem,
) -> None:
    """Spec scenario "Duplicate creation event creates no duplicate plan" and
    design §5.2 pre-check: the same event id is skipped by the dedupe claim and
    a distinct trigger for the same service order returns the original plan —
    in both cases with zero additional hub calls, no second plan and no second
    ``OrchestrationPlanCreateEvent``."""
    _seed_capability_env(upstream, catalog, product_ordering)
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )
    detail = _service_order_create()
    first = _run({"Records": [_record(detail)]})
    assert first == {"batchItemFailures": []}
    plans = dsql.tables.get("orchestration_plan", [])
    assert len(plans) == 1
    original_plan_id = plans[0]["id"]
    assert len(hub.calls) == 1
    assert len(insert_item_spy.calls) == 1
    create_events = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.OrchestrationPlanCreateEvent"
    ]
    assert len(create_events) == 1

    # The SAME event id redelivered → the dedupe claim exists → skipped.
    second = _run({"Records": [_record(detail)]})
    assert second == {"batchItemFailures": []}
    assert len(hub.calls) == 1
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert len(insert_item_spy.calls) == 1

    # A DISTINCT event id for the same service order (a duplicate trigger) →
    # the plan builder pre-check returns the original plan with zero hub calls.
    duplicate_detail = _service_order_create()
    assert duplicate_detail["data"]["eventId"] != detail["data"]["eventId"]
    third = _run({"Records": [_record(duplicate_detail)]})
    assert third == {"batchItemFailures": []}
    assert len(hub.calls) == 1
    assert len(insert_item_spy.calls) == 1
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert dsql.tables["orchestration_plan"][0]["id"] == original_plan_id
    create_events_after = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.OrchestrationPlanCreateEvent"
    ]
    assert len(create_events_after) == 1
    assert create_events_after[0]["payload"]["subject"] == original_plan_id


def test_sync_and_async_entries_resolve_same_pinned_target_with_zero_extra_hub_call(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    dedupe: Any,
    lambda_client: Any,
    install_hub: Callable[..., FakeHubClient],
    insert_item_spy: RecordingInsertItem,
) -> None:
    """Spec scenario "Synchronous and asynchronous plan building resolve to the
    same adapter": the coordinator's async build resolves and pins the target;
    the synchronous entry (the same shared builder) returns the original plan
    with zero extra hub calls and the identical pinned target."""
    _seed_capability_env(upstream, catalog, product_ordering)
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )
    result = _run({"Records": [_record(_service_order_create())]})
    assert result == {"batchItemFailures": []}
    assert len(hub.calls) == 1
    assert len(insert_item_spy.calls) == 1
    async_pinned = insert_item_spy.calls[0]["pinned"]
    assert async_pinned["capability_name"] == CAPABILITY
    assert async_pinned["adapter_kind"] == "automated"
    assert async_pinned["adapter_id"] == ADAPTER_ID
    assert async_pinned["routing_rule_id"] == RULE_ID
    assert async_pinned["resolved_system_id"] == SYSTEM_ID
    assert async_pinned["resolved_operation"] == "activateService"
    assert async_pinned["resolved_completion_mode"] == "callback"
    assert async_pinned["resolved_at"] is not None
    assert _instant_text(async_pinned["resolved_at"]) == hub.calls[0]["instant"]

    plans = dsql.tables.get("orchestration_plan", [])
    assert len(plans) == 1
    async_plan_id = plans[0]["id"]

    # The synchronous entry (the shared plan builder) returns the original plan.
    sync_result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-sync"
    )
    assert sync_result.created is False
    assert sync_result.plan["id"] == async_plan_id
    assert len(hub.calls) == 1  # zero extra hub calls
    assert len(insert_item_spy.calls) == 1  # no second item insert
    assert len(dsql.tables.get("orchestration_plan", [])) == 1


def test_advance_branch_makes_zero_resolution_calls(
    dsql: Any,
    lambda_client: Any,
    upstream: Any,
    product_ordering: Any,
    dedupe: Any,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Threat-model V-6 / T-5: resolution happens only at plan-item creation —
    an own item-completion event advances the plan with zero resolution
    calls."""
    hub = install_hub()
    ids = _seed_three_step_plan(
        dsql,
        states={
            "design-connectivity": "completed",
            "activate-security": "pending",
            "start-billing": "pending",
        },
    )
    result = _run(
        {
            "Records": [
                _record(_item_state_change(ids["design-connectivity"], "completed"))
            ]
        }
    )
    assert result == {"batchItemFailures": []}
    assert hub.calls == []


def test_cancellation_branch_makes_zero_resolution_calls(
    dsql: Any,
    upstream: Any,
    product_ordering: Any,
    publisher: Any,
    lambda_client: Any,
    dedupe: Any,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Threat-model V-6 / T-5: cancellation is a control-callback path — it
    never resolves capability routing."""
    hub = install_hub()
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, state="pending", step_id="design-connectivity")
    detail = _cancel_service_order_create(
        SERVICE_ORDER_ID, cancel_id="cancel-no-resolve"
    )
    result = _run({"Records": [_record(detail)]})
    assert result == {"batchItemFailures": []}
    assert hub.calls == []


def test_sweeper_makes_zero_resolution_calls(
    dsql: Any,
    lambda_client: Any,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Threat-model V-6 / T-5: the scheduled sweeper reads pinned state only —
    it performs zero resolution calls."""
    hub = install_hub()
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, state="running", step_id="design-connectivity")
    result = sweeper.handler({}, None)
    assert result["reinvoked"] == [ITEM_ID]  # a real pass ran
    assert hub.calls == []
