"""Unit tests for the shared idempotent plan builder (task 4.3) and the
four-date snapshot + initial dates (add-four-date-model task 3.4).

Covers the spec scenarios: "Plan is built and persisted" (three items wired
in dependency order, pattern version + PONR recorded), "Multi-site fan-out
produces per-site items", "Synchronous trigger returns the original result",
"Duplicate creation event creates no duplicate plan" (no second plan, no
second event), "New pattern drives a new plan without deploy" and "In-flight
plan keeps its pattern version" (version stamped from the published read,
never re-resolved mid-flight).

Task 3.4 covers: "Plan built with no committed date exposes requested and
computed forecast", "Fallback applies until a committed date is set", "A
dependent product's forecast starts after its prerequisite", "A committed
date replaces the fallback" at build, the snapshot (`acceptance_date`,
`lead_time_days`, `product_dependencies` excluding later deleted items) and
"`lead_time_days` snapshotted from the defaults reader".
"""

from __future__ import annotations

import json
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
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import plan_builder

from .conftest import (
    PATTERN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SERVICE_ORDER_ITEM_ID,
    SPEC_ID,
    default_steps,
    resolved_pattern,
    service_order,
    service_order_item,
)

RETRY = {
    "maxAttempts": 3,
    "initialInterval": "PT30S",
    "backoffCoefficient": 2.0,
    "maxInterval": "PT15M",
}

#: The fixed build-time clock: after acceptance (2027-01-15) and before the
#: fallback SLA basis (2027-01-29), so an on-track item is not overdue.
BUILD_NOW = datetime(2027, 1, 16, tzinfo=UTC)


class _FakeSchedulingDefaults:
    """Injectable scheduling-defaults provider (the task 1.2 seam)."""

    def __init__(self, lead_time_days: int = 14, at_risk_window_days: int = 0) -> None:
        self._defaults: SchedulingDefaults = parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": lead_time_days,
                    "atRiskWindowDays": at_risk_window_days,
                }
            )
        )

    def get(self) -> SchedulingDefaults:
        return self._defaults


@pytest.fixture(autouse=True)
def scheduling_defaults() -> Iterator[_FakeSchedulingDefaults]:
    """Inject the shipped 14-day / 0-day defaults so no test reaches SSM."""
    provider = _FakeSchedulingDefaults()
    set_scheduling_defaults_reader(provider)
    yield provider
    reset_scheduling_defaults_reader()


def _product_order_item(
    item_id: str,
    *,
    action: str = "add",
    relationships: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One ``productOrderItem`` of the product-order read."""
    item: dict[str, Any] = {
        "id": item_id,
        "action": action,
        "product": {"@type": "Product", "productSpecification": {"id": SPEC_ID}},
    }
    if relationships:
        item["productOrderItemRelationship"] = relationships
    return item


def _product_order(
    *,
    creation_date: str | None = "2027-01-15T00:00:00Z",
    requested_completion_date: str | None = "2027-03-31T00:00:00Z",
    expected_completion_date: str | None = None,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A product-ordering ``ProductOrder`` read shape (the dates, the items
    and their ``productOrderItemRelationship`` entries the plan builder
    consumes)."""
    order: dict[str, Any] = {
        "id": PRODUCT_ORDER_ID,
        "href": f"/tmf-api/productOrderingManagement/v5/productOrder/{PRODUCT_ORDER_ID}",
        "@type": "ProductOrder",
        "state": "inProgress",
        "productOrderItem": items if items is not None else [_product_order_item("1")],
    }
    if creation_date is not None:
        order["creationDate"] = creation_date
    if requested_completion_date is not None:
        order["requestedCompletionDate"] = requested_completion_date
    if expected_completion_date is not None:
        order["expectedCompletionDate"] = expected_completion_date
    return order


def _service_order_item_with_poi(
    *,
    item_id: str = SERVICE_ORDER_ITEM_ID,
    spec_id: str = SPEC_ID,
    sites: list[str] | None = None,
    product_order_item_id: str | None = None,
) -> dict[str, Any]:
    """A service order item carrying ``productOrderItemId`` (the join key to
    the product order item — design › D1)."""
    item = service_order_item(item_id=item_id, spec_id=spec_id, sites=sites)
    if product_order_item_id is not None:
        item["productOrderItemId"] = product_order_item_id
    return item


@pytest.fixture(autouse=True)
def product_order_env(product_ordering: Any) -> Any:
    """Seed the default product order read (accepted 2027-01-15, requested
    2027-03-31, no committed date) for every test in this module."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order()
    return product_ordering


def _fan_out_steps() -> list[dict[str, Any]]:
    """A pattern with a per-site fan-out group (the multi-site shape)."""
    return [
        {
            "id": "notify",
            "kind": "manualTask",
            "assigneeRole": "orderOperations",
            "taskType": "notifyCustomer",
            "dependsOn": [],
            "retryPolicy": RETRY,
            "timeout": "P3D",
            "ponr": False,
        },
        {
            "id": "per-site",
            "kind": "fanOut",
            "repeats": ["activate"],
            "dependsOn": ["notify"],
            "retryPolicy": RETRY,
            "timeout": "P10D",
            "ponr": False,
        },
        {
            "id": "activate",
            "kind": "callSystem",
            "system": "oso",
            "operation": "activateService",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": RETRY,
            "timeout": "P10D",
            "ponr": False,
        },
    ]


@pytest.fixture
def three_step_pattern(catalog: Any) -> Any:
    """The design › Test design hooks seed: a published pattern with three
    dependent steps (one PONR-flagged, one named milestone)."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    return catalog.patterns[PATTERN_ID]


@pytest.fixture
def three_step_order(upstream: Any) -> dict[str, Any]:
    order = service_order(
        items=[service_order_item(spec_id=SPEC_ID)],
        requested_completion_date="2027-01-15T00:00:00Z",
    )
    upstream.orders[SERVICE_ORDER_ID] = order
    return order


# ==========================================================================
# Plan is built and persisted
# ==========================================================================


def test_plan_is_built_and_persisted(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    three_step_pattern: Any,
    three_step_order: Any,
) -> None:
    """Spec scenario "Plan is built and persisted": a persisted plan exists
    with three plan items wired in the pattern's dependency order, each
    recording its pattern version and PONR position."""
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )
    assert result.created is True
    plan = result.plan
    assert plan["service_order_id"] == SERVICE_ORDER_ID
    assert plan["product_order_id"] == PRODUCT_ORDER_ID
    assert plan["state"] == "active"
    assert plan["generation"] == 1

    items = result.items
    assert len(items) == 3
    by_step = {item["step_id"]: item for item in items}
    # Dependency order: design-connectivity → activate-security → start-billing.
    assert by_step["design-connectivity"]["depends_on"] == []
    assert by_step["activate-security"]["depends_on"] == [
        by_step["design-connectivity"]["id"]
    ]
    assert by_step["start-billing"]["depends_on"] == [
        by_step["activate-security"]["id"]
    ]
    # Pattern version + PONR recorded on every item.
    for item in items:
        assert item["pattern_id"] == PATTERN_ID
        assert item["pattern_version"] == 1
        assert item["service_order_item_id"] == SERVICE_ORDER_ITEM_ID
        assert item["state"] == "pending"
    assert by_step["activate-security"]["ponr"] is True
    assert by_step["design-connectivity"]["ponr"] is False
    # The named step is the milestone (D13/m-1104).
    assert by_step["activate-security"]["step_name"] == "Service live"
    # The due date comes from the requested completion date.
    assert by_step["design-connectivity"]["due_date"] is not None
    # The build-time input fingerprint is persisted for the diff engine
    # (m-1166 — the dedicated typed column, NOT the resume_state slot).
    fingerprint = by_step["design-connectivity"]["input_fingerprint"]
    assert fingerprint
    assert fingerprint == plan_builder.input_fingerprint(
        three_step_order["serviceOrderItem"][0]
    )
    # The fingerprint is NOT stored in the rollover-owned resume_state slot.
    assert by_step["design-connectivity"]["resume_state"] is None

    # Exactly one OrchestrationPlanCreateEvent: committed in the same
    # transaction and published post-commit.
    outbox_rows = dsql.tables.get("orchestration_outbox", [])
    assert len(outbox_rows) == 1
    envelope = outbox_rows[0]["payload"]
    assert envelope["type"] == "galaxy.orchestration.OrchestrationPlanCreateEvent"
    assert envelope["subject"] == plan["id"]
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"] == "corr-1"
    assert len(publisher.published) == 1
    assert publisher.published[0]["id"] == outbox_rows[0]["id"]


# ==========================================================================
# Multi-site fan-out produces per-site items
# ==========================================================================


def test_multi_site_fan_out_produces_per_site_items(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """Spec scenario "Multi-site fan-out produces per-site items": a three-
    site order expands the fan-out step into one item per site."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=_fan_out_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(spec_id=SPEC_ID, sites=["site-a", "site-b", "site-c"])
        ]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )
    items = result.items
    # notify + per-site join + one activate per site.
    assert len(items) == 5
    activate_items = [item for item in items if item["step_id"] == "activate"]
    assert len(activate_items) == 3
    assert {item["site_id"] for item in activate_items} == {
        "site-a",
        "site-b",
        "site-c",
    }
    # Each per-site item is independently trackable (its own row id) and
    # depends on the notify step (the group root's dependency).
    for item in activate_items:
        assert item["id"]
        notify = next(i for i in items if i["step_id"] == "notify")
        assert notify["id"] in item["depends_on"]
    # The join item depends on every leaf member instance.
    join = next(item for item in items if item["step_id"] == "per-site")
    assert set(join["depends_on"]) == {item["id"] for item in activate_items}
    assert join["site_id"] is None


# ==========================================================================
# Synchronous trigger returns the original result / duplicate creation
# ==========================================================================


def test_synchronous_trigger_returns_the_original_result(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    three_step_pattern: Any,
    three_step_order: Any,
) -> None:
    """Spec scenario "Synchronous trigger returns the original result": the
    second build returns the original plan; no second plan is created. (The
    fake has no unique-constraint enforcement — the ``violate_unique`` hook
    stands in for the real ``UNIQUE (service_order_id)`` backstop.)"""
    first = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )
    assert first.created is True
    dsql.violate_unique("INSERT INTO orchestration_plan")
    second = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-2"
    )
    assert second.created is False
    assert second.plan["id"] == first.plan["id"]
    # No second plan row, no second event.
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert len(dsql.tables.get("orchestration_outbox", [])) == 1
    assert len(publisher.published) == 1


def test_duplicate_creation_event_creates_no_duplicate_plan(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    three_step_pattern: Any,
    three_step_order: Any,
) -> None:
    """Spec scenario "Duplicate creation event creates no duplicate plan":
    the unique ``(service_order_id)`` backstop fires, the transaction rolls
    back (its outbox row with it) and the original plan is returned — no
    second plan, no further event."""
    from .conftest import PLAN_ID, seed_plan

    seed_plan(dsql, plan_id=PLAN_ID)
    dsql.violate_unique("INSERT INTO orchestration_plan")
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )
    assert result.created is False
    assert result.plan["id"] == PLAN_ID
    # The rolled-back transaction stored nothing: no second plan, no second
    # outbox row, nothing published.
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


# ==========================================================================
# New products need catalog data and patterns, not code
# ==========================================================================


def test_new_pattern_drives_a_new_plan_without_deploy(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """Spec scenario "New pattern drives a new plan without deploy": a newly
    published version (v2) drives a NEW plan built from v2 — the version is
    read at build time, no redeployment."""
    catalog.spec_refs[SPEC_ID] = "pattern-v2"
    catalog.patterns["pattern-v2"] = resolved_pattern(
        pattern_id="pattern-v2", version=2, steps=default_steps()
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )
    assert result.created is True
    for item in result.items:
        assert item["pattern_version"] == 2
        assert item["pattern_id"] == "pattern-v2"


def test_in_flight_plan_keeps_its_pattern_version(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """Spec scenario "In-flight plan keeps its pattern version": a plan built
    from v1 keeps v1 on its items even after v2 is published (the version is
    stamped at build time, never re-resolved mid-flight)."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=default_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )
    first = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )
    assert all(item["pattern_version"] == 1 for item in first.items)

    # v2 is published while the plan is in flight (a new pattern version is
    # a new row; the spec's ref moves to it).
    catalog.patterns["pattern-v2"] = resolved_pattern(
        pattern_id="pattern-v2", version=2, steps=default_steps()
    )
    catalog.spec_refs[SPEC_ID] = "pattern-v2"

    # The in-flight plan is untouched: its items still carry version 1.
    from galaxy_common import db
    from orchestration import deps, repository

    items = db.transaction(
        lambda conn: repository.load_items_for_plan(conn, first.plan["id"]),
        provider=deps.get_provider(),
    )
    assert all(item["pattern_version"] == 1 for item in items)
    assert all(item["pattern_id"] == PATTERN_ID for item in items)


# ==========================================================================
# Error paths
# ==========================================================================


def test_unknown_service_order_is_404(dsql: Any, upstream: Any) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order("no-such-order", correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND


def test_service_order_without_product_order_reference_is_409(
    dsql: Any, upstream: Any, catalog: Any
) -> None:
    upstream.orders[SERVICE_ORDER_ID] = {
        "id": SERVICE_ORDER_ID,
        "serviceOrderItem": [],
        "relatedEntity": [],
    }
    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(SERVICE_ORDER_ID, correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_item_without_service_specification_is_400(
    dsql: Any, upstream: Any, catalog: Any
) -> None:
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[{"id": "soi-x", "service": {}}]
    )
    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(SERVICE_ORDER_ID, correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION


def test_spec_without_published_pattern_is_409(
    dsql: Any, upstream: Any, catalog: Any
) -> None:
    """The attach gate guarantees ``published``; a missing ref or a
    non-published version is a catalog state conflict, not an outage."""
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )
    # No spec ref registered → the fake raises the state conflict.
    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(SERVICE_ORDER_ID, correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_site_of_reads_id_or_code() -> None:
    """The m-0437 lesson: a place entry's ``code`` (CPQ-shaped) is read
    alongside ``id`` — a reader taking only one shape silently drops sites."""
    assert plan_builder.site_of({"service": {"place": [{"id": "site-a"}]}}) == "site-a"
    assert (
        plan_builder.site_of({"service": {"place": [{"code": "site-b"}]}}) == "site-b"
    )
    assert plan_builder.site_of({"service": {"place": []}}) is None
    assert plan_builder.sites_of(
        {"service": {"place": [{"code": "s1"}, {"id": "s2"}, {"code": "s1"}]}}
    ) == ["s1", "s2"]


# ==========================================================================
# add-four-date-model (task 3.4): the plan snapshot and initial four dates
# ==========================================================================


def test_plan_built_without_committed_date_exposes_requested_and_computed_forecast(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """Spec scenario "Plan built with no committed date exposes requested and
    computed forecast" + "Fallback applies until a committed date is set":
    accepted 2027-01-15, requested 2027-03-31, no committed date, 14-day
    default lead time — every item carries requested 2027-03-31, committed
    null, forecast 2027-01-29, SLA basis 2027-01-29 source ``leadTimeFallback``;
    the order is read once and the snapshot is persisted. The service order's
    own requested date (2027-04-15) is NOT the requested date — the product
    order's ``requestedCompletionDate`` is."""
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")],
        requested_completion_date="2027-04-15T00:00:00Z",
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )

    # The product order is read exactly once; the snapshot is persisted.
    assert product_ordering.calls == [PRODUCT_ORDER_ID]
    plan = result.plan
    assert plan["acceptance_date"] == "2027-01-15T00:00:00+00:00"
    assert plan["lead_time_days"] == 14
    assert plan["product_dependencies"] == []

    assert len(result.items) == 3
    for item in result.items:
        assert item["requested_date"] == "2027-03-31T00:00:00+00:00"
        # due_date stays the requested-date alias (written in lockstep).
        assert item["due_date"] == item["requested_date"]
        assert item["committed_date"] is None
        assert item["forecast_date"] == "2027-01-29T00:00:00+00:00"
        assert item["actual_date"] is None
        assert item["sla_basis_date"] == "2027-01-29T00:00:00+00:00"
        assert item["sla_basis_source"] == "leadTimeFallback"
        assert item["at_risk"] is False
        assert item["overdue"] is False
        assert item["derived_status"] == "onTrack"
        # The service order item's productOrderItemId maps onto the plan item.
        assert item["product_order_item_id"] == "1"


def test_acceptance_anchor_is_the_utc_calendar_date_and_the_snapshot_keeps_the_instant(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """An offset ``creationDate`` is normalised to a UTC instant in the
    snapshot (``2027-01-16T01:30:00+02:00`` = ``2027-01-15T23:30:00Z``), and
    the fallback basis anchors on that instant's UTC calendar date
    (2027-01-15 + 14 = 2027-01-29, not 2027-01-30)."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        creation_date="2027-01-16T01:30:00+02:00"
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    assert result.plan["acceptance_date"] == "2027-01-15T23:30:00+00:00"
    for item in result.items:
        assert item["sla_basis_date"] == "2027-01-29T00:00:00+00:00"
        assert item["forecast_date"] == "2027-01-29T00:00:00+00:00"
        assert item["sla_basis_source"] == "leadTimeFallback"


def test_committed_date_on_the_order_replaces_the_fallback_basis_at_build(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """Spec scenario "A committed date replaces the fallback": the order's
    ``expectedCompletionDate`` 2027-02-20 is the items' committed date and
    their SLA basis (source ``committed``); the forecast stays acceptance +
    lead time (2027-01-29)."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-20T00:00:00Z"
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    for item in result.items:
        assert item["committed_date"] == "2027-02-20T00:00:00+00:00"
        assert item["requested_date"] == "2027-03-31T00:00:00+00:00"
        assert item["forecast_date"] == "2027-01-29T00:00:00+00:00"
        assert item["sla_basis_date"] == "2027-02-20T00:00:00+00:00"
        assert item["sla_basis_source"] == "committed"
        assert item["at_risk"] is False
        assert item["overdue"] is False
        assert item["derived_status"] == "onTrack"


def _outbox_envelopes(dsql: Any, event_type: str) -> list[dict[str, Any]]:
    """The committed outbox envelopes of one ``galaxy.orchestration.*`` type."""
    return [
        row["payload"]
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == f"galaxy.orchestration.{event_type}"
    ]


def test_committed_date_before_the_forecast_starts_the_item_at_risk(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """The initial derived status follows the shared rule: basis 2027-01-20
    (committed), forecast 2027-01-29 → At-Risk (strict ``forecast > basis``)
    and not Overdue at the build instant 2027-01-16."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-01-20T00:00:00Z"
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    for item in result.items:
        assert item["sla_basis_date"] == "2027-01-20T00:00:00+00:00"
        assert item["sla_basis_source"] == "committed"
        assert item["at_risk"] is True
        assert item["overdue"] is False
        assert item["derived_status"] == "atRisk"


def test_build_time_at_risk_item_publishes_one_raise_event(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """CR-3 / spec scenario "A forecast past the committed date raises
    At-Risk": an item that is already At-Risk when the plan is built publishes
    exactly one ``PlanItemAtRiskRaisedEvent`` per item in the plan-build
    transaction — reason ``forecast-past-basis``, subject the item id, the
    ``orderid`` and ``correlationid`` extensions populated — so the enabled
    at-risk notification rule fires and a later clear has a matching raise."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-01-20T00:00:00Z"
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-atrisk", now=BUILD_NOW
    )
    assert len(result.items) == 3
    at_risk_ids = {item["id"] for item in result.items if item["at_risk"] is True}
    assert len(at_risk_ids) == 3

    raises = _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")
    # Exactly one raise per At-Risk item, committed with the plan (plus the one
    # plan-create event — nothing else).
    assert len(raises) == len(at_risk_ids)
    assert {env["subject"] for env in raises} == at_risk_ids
    assert len(dsql.tables.get("orchestration_outbox", [])) == len(at_risk_ids) + 1
    for envelope in raises:
        assert envelope["source"] == "urn:galaxy:orchestration"
        assert envelope["orderid"] == PRODUCT_ORDER_ID
        assert envelope["correlationid"] == "corr-atrisk"
        body = envelope["data"]["event"]["planItem"]
        assert body["atRisk"] is True
        assert body["reason"] == "forecast-past-basis"
        assert body["forecastDate"] == "2027-01-29T00:00:00+00:00"
        assert body["slaBasisDate"] == "2027-01-20T00:00:00+00:00"
        assert body["derivedStatus"] == "atRisk"
        assert body["productOrderItemId"] == "1"
    # Every committed outbox row (plan create + raises) is published.
    assert {env["id"] for env in publisher.published} == {
        row["id"] for row in dsql.tables.get("orchestration_outbox", [])
    }


def test_first_advance_does_not_duplicate_the_build_time_at_risk_raise(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    lambda_client: Any,
    three_step_pattern: Any,
) -> None:
    """The build-time raise is the item's single entry event: the coordinator's
    first advance evaluates the stored ``at_risk=True`` against the same
    derived value and must not publish a second ``PlanItemAtRiskRaisedEvent``."""
    from orchestration import coordinator

    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-01-20T00:00:00Z"
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-atrisk", now=BUILD_NOW
    )
    raises_before = _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")
    assert len(raises_before) == len(result.items)

    coordinator._advance_plan(result.plan["id"], correlation_id="corr-advance")

    raises_after = _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")
    assert len(raises_after) == len(raises_before)
    assert {env["id"] for env in raises_after} == {env["id"] for env in raises_before}
    # The items are still At-Risk after the advance.
    assert all(
        row["at_risk"] is True for row in dsql.tables.get("orchestration_plan_item", [])
    )


def test_initial_derived_status_is_on_track_when_forecast_is_on_or_before_basis(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """At the 0-day default window a forecast on or before the basis
    (2027-01-29 ≤ 2027-02-05) is not At-Risk — and an on-track item publishes
    no ``PlanItemAtRiskRaisedEvent``."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-05T00:00:00Z"
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    for item in result.items:
        assert item["at_risk"] is False
        assert item["derived_status"] == "onTrack"
    assert _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent") == []


def test_initial_derived_status_uses_the_configured_at_risk_window(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """A configured 10-day window marks a forecast within 10 days before the
    basis (basis 2027-02-05, forecast 2027-01-29 > 2027-01-26) At-Risk — the
    window comes from the same scheduling-defaults read as the lead time, and
    each such item publishes one raise with reason ``forecast-within-window``."""
    set_scheduling_defaults_reader(
        _FakeSchedulingDefaults(lead_time_days=14, at_risk_window_days=10)
    )
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        expected_completion_date="2027-02-05T00:00:00Z"
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-window", now=BUILD_NOW
    )
    for item in result.items:
        assert item["sla_basis_date"] == "2027-02-05T00:00:00+00:00"
        assert item["forecast_date"] == "2027-01-29T00:00:00+00:00"
        assert item["at_risk"] is True
        assert item["derived_status"] == "atRisk"
    raises = _outbox_envelopes(dsql, "PlanItemAtRiskRaisedEvent")
    assert len(raises) == len(result.items)
    assert {env["subject"] for env in raises} == {item["id"] for item in result.items}
    for envelope in raises:
        assert envelope["data"]["event"]["planItem"]["reason"] == (
            "forecast-within-window"
        )
        assert envelope["orderid"] == PRODUCT_ORDER_ID
        assert envelope["correlationid"] == "corr-window"


def test_dependent_product_relies_on_forecasts_after_its_prerequisite(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """Spec scenario "A dependent product's forecast starts after its
    prerequisite": products A and B where B declares an order item
    relationship ``reliesOn`` to A — pi-a forecasts 2027-01-29 and pi-b
    forecasts 2027-02-12; the dependency edge is snapshotted on the plan."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        items=[
            _product_order_item("oi-a"),
            _product_order_item(
                "oi-b",
                relationships=[{"id": "oi-a", "relationshipType": "reliesOn"}],
            ),
        ]
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            _service_order_item_with_poi(item_id="soi-a", product_order_item_id="oi-a"),
            _service_order_item_with_poi(item_id="soi-b", product_order_item_id="oi-b"),
        ]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    a_items = [i for i in result.items if i["service_order_item_id"] == "soi-a"]
    b_items = [i for i in result.items if i["service_order_item_id"] == "soi-b"]
    assert len(a_items) == 3 and len(b_items) == 3
    assert {i["forecast_date"] for i in a_items} == {"2027-01-29T00:00:00+00:00"}
    assert {i["forecast_date"] for i in b_items} == {"2027-02-12T00:00:00+00:00"}
    assert {i["product_order_item_id"] for i in a_items} == {"oi-a"}
    assert {i["product_order_item_id"] for i in b_items} == {"oi-b"}
    # SLA basis stays the order-level acceptance + lead time for every item.
    assert {i["sla_basis_date"] for i in result.items} == {"2027-01-29T00:00:00+00:00"}
    # B's 2027-02-12 forecast is past its 2027-01-29 basis → At-Risk at build.
    assert {i["derived_status"] for i in a_items} == {"onTrack"}
    assert {i["derived_status"] for i in b_items} == {"atRisk"}
    assert result.plan["product_dependencies"] == [
        {
            "itemId": "oi-b",
            "dependsOnItemId": "oi-a",
            "relationshipType": "reliesOn",
        }
    ]


def test_product_dependency_snapshot_excludes_items_deleted_from_the_order(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """The snapshot (design › Data model) is the order's
    ``reliesOn``/``dependsOn`` edges between items **present** on the order:
    an edge to an item that is no longer on the order (deleted later) and a
    non-dependency relationship (``bundles``) never reach the snapshot."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order(
        items=[
            _product_order_item("oi-a"),
            _product_order_item(
                "oi-b",
                relationships=[
                    {"id": "oi-a", "relationshipType": "dependsOn"},
                    {"id": "oi-deleted", "relationshipType": "reliesOn"},
                    {"id": "oi-a", "relationshipType": "bundles"},
                ],
            ),
        ]
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            _service_order_item_with_poi(item_id="soi-b", product_order_item_id="oi-b")
        ]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    assert result.plan["product_dependencies"] == [
        {
            "itemId": "oi-b",
            "dependsOnItemId": "oi-a",
            "relationshipType": "dependsOn",
        }
    ]
    # B still forecasts after its present prerequisite (2027-01-29 + 14 days).
    for item in result.items:
        assert item["forecast_date"] == "2027-02-12T00:00:00+00:00"


def test_lead_time_days_snapshotted_from_the_scheduling_defaults_reader(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """Spec scenario "The configured default lead time applies to every
    product": the defaults reader is set to 21 days — the snapshot is 21 and
    every item forecasts and bases on acceptance + 21 = 2027-02-05."""
    set_scheduling_defaults_reader(
        _FakeSchedulingDefaults(lead_time_days=21, at_risk_window_days=0)
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    assert result.plan["lead_time_days"] == 21
    for item in result.items:
        assert item["forecast_date"] == "2027-02-05T00:00:00+00:00"
        assert item["sla_basis_date"] == "2027-02-05T00:00:00+00:00"
        assert item["sla_basis_source"] == "leadTimeFallback"


def test_lead_time_snapshot_is_not_altered_by_a_later_configuration_change(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """Spec scenario "A lead-time configuration change does not alter an
    in-flight plan": the plan built with the 14-day default keeps its snapshot
    and 2027-01-29 basis after the reader changes to 21 days."""
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    first = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
    )
    assert first.plan["lead_time_days"] == 14

    set_scheduling_defaults_reader(
        _FakeSchedulingDefaults(lead_time_days=21, at_risk_window_days=0)
    )
    from galaxy_common import db
    from orchestration import deps, repository

    plan = db.transaction(
        lambda conn: repository.load_plan(conn, first.plan["id"]),
        provider=deps.get_provider(),
    )
    items = db.transaction(
        lambda conn: repository.load_items_for_plan(conn, first.plan["id"]),
        provider=deps.get_provider(),
    )
    assert plan is not None and plan["lead_time_days"] == 14
    assert {item["sla_basis_date"] for item in items} == {"2027-01-29T00:00:00+00:00"}
    assert {item["forecast_date"] for item in items} == {"2027-01-29T00:00:00+00:00"}


def test_product_order_read_failure_stores_no_plan(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    three_step_pattern: Any,
) -> None:
    """The plan needs the product order's dates and dependency snapshot: a
    missing product order raises before any write — no plan, no outbox row,
    nothing published."""
    product_ordering.orders.clear()
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[_service_order_item_with_poi(product_order_item_id="1")]
    )
    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-1", now=BUILD_NOW
        )
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND
    assert dsql.tables.get("orchestration_plan", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
