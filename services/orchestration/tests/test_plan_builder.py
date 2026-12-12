"""Unit tests for the shared idempotent plan builder (task 4.3).

Covers the spec scenarios: "Plan is built and persisted" (three items wired
in dependency order, pattern version + PONR recorded), "Multi-site fan-out
produces per-site items", "Synchronous trigger returns the original result",
"Duplicate creation event creates no duplicate plan" (no second plan, no
second event), "New pattern drives a new plan without deploy" and "In-flight
plan keeps its pattern version" (version stamped from the published read,
never re-resolved mid-flight).
"""

from __future__ import annotations

from typing import Any

import pytest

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
