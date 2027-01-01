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
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import pytest

from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from galaxy_fulfillment_dsl.expand import Sample, expand
from orchestration import deps, plan_builder, repository
from orchestration.hub_client import ResolutionOutcome

from .conftest import (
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
# Capability resolution at plan-item creation (task 3.3)
# ==========================================================================

ADAPTER_ID = "2b3c4d5e-0000-4000-8000-000000000002"
RULE_ID = "3c4d5e6f-0000-4000-8000-000000000003"
SYSTEM_ID = "acme-fulfillment"
CAPABILITY = "activateService"
MANUAL_CAPABILITY = "provisionDevice"


def _capability_order(
    *,
    vendor: Any = "ACME",
    country: Any = "US",
    customer: Any = "cust-1",
    product_spec: Any = "ps-sdwan-100",
    service_order_id: str = SERVICE_ORDER_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    item_id: str = SERVICE_ORDER_ITEM_ID,
    product_order_item_id: str = "poi-1",
    sites: list[str] | None = None,
    extra_related_party: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A service order + product order pair carrying the order context
    attributes (design §5.1): customer relatedParty, item characteristics
    country/vendor, and the matching product order item's specification id."""
    characteristics: dict[str, Any] = {}
    if vendor is not None:
        characteristics["vendor"] = vendor
    if country is not None:
        characteristics["country"] = country
    item = service_order_item(
        item_id=item_id, spec_id=SPEC_ID, characteristics=characteristics, sites=sites
    )
    item["productOrderItemId"] = product_order_item_id
    related_party: list[dict[str, Any]] = [
        {
            "role": "customer",
            "id": customer,
            "@type": "RelatedPartyRefOrPartyRoleRef",
        }
    ]
    if extra_related_party:
        related_party.extend(extra_related_party)
    order = service_order(
        service_order_id=service_order_id,
        product_order_id=product_order_id,
        items=[item],
        relatedParty=related_party,
    )
    product_order = {
        "id": product_order_id,
        "productOrderItem": [
            {
                "id": product_order_item_id,
                "product": {
                    "productSpecification": {
                        "id": product_spec,
                        "name": "SD-WAN",
                    }
                },
            }
        ],
    }
    return order, product_order


# --------------------------------------------------------------------------
# order_context — pure context derivation (design §5.1, F-3)
# --------------------------------------------------------------------------


def test_order_context_derives_customer_product_spec_region_and_vendor() -> None:
    """design §5.1: customerId from the relatedParty role customer,
    productSpecificationId from the matching product order item,
    region/vendor from the service order item characteristics."""
    order, product_order = _capability_order(
        vendor="ACME", country="US", customer="cust-1", product_spec="ps-sdwan-100"
    )
    soi = order["serviceOrderItem"][0]
    assert plan_builder.order_context(order, product_order, soi) == {
        "customerId": "cust-1",
        "productSpecificationId": "ps-sdwan-100",
        "region": "US",
        "vendor": "ACME",
    }


def test_order_context_omits_absent_attributes() -> None:
    """An absent attribute is omitted from the context (never None), so it
    matches only rules that do not declare it."""
    order: dict[str, Any] = {
        "id": "so-1",
        "relatedParty": [{"role": "productOrder", "id": "po-1"}],
        "serviceOrderItem": [{"id": "soi-1", "service": {"serviceCharacteristic": []}}],
    }
    soi = order["serviceOrderItem"][0]
    assert plan_builder.order_context(order, None, soi) == {}
    assert plan_builder.order_context(order, {"productOrderItem": []}, soi) == {}


def test_order_context_ignores_unmatched_product_order_item() -> None:
    order, _product_order = _capability_order()
    soi = order["serviceOrderItem"][0]
    other_product_order = {
        "id": PRODUCT_ORDER_ID,
        "productOrderItem": [{"id": "poi-other", "product": {}}],
    }
    context = plan_builder.order_context(order, other_product_order, soi)
    assert "productSpecificationId" not in context
    assert context == {
        "customerId": "cust-1",
        "region": "US",
        "vendor": "ACME",
    }


@pytest.mark.parametrize("bad_value", ["", "v" * 257, 123, None, ["ACME"]])
def test_order_context_omits_invalid_vendor_and_country_values(bad_value: Any) -> None:
    """F-3: a characteristic value that the hub resolution query would reject
    (empty, over 256 characters, non-string) is omitted so the item still
    resolves on the remaining context (possibly manual fallback)."""
    order, product_order = _capability_order(vendor=bad_value, country=bad_value)
    soi = order["serviceOrderItem"][0]
    context = plan_builder.order_context(order, product_order, soi)
    assert "vendor" not in context
    assert "region" not in context
    assert context["customerId"] == "cust-1"
    assert context["productSpecificationId"] == "ps-sdwan-100"


def test_order_context_keeps_a_256_character_value() -> None:
    """The hub accepts values up to 256 characters (inclusive)."""
    exactly_256 = "v" * 256
    order, product_order = _capability_order(vendor=exactly_256, country="US")
    soi = order["serviceOrderItem"][0]
    assert (
        plan_builder.order_context(order, product_order, soi)["vendor"] == exactly_256
    )


def test_order_context_omits_overlong_and_empty_customer_and_product_spec() -> None:
    """F-3 applies to every context attribute: an over-long or empty
    customerId / productSpecificationId is omitted too, keeping the query
    valid rather than failing the plan build permanently."""
    order, product_order = _capability_order(customer="c" * 257, product_spec="p" * 257)
    soi = order["serviceOrderItem"][0]
    context = plan_builder.order_context(order, product_order, soi)
    assert "customerId" not in context
    assert "productSpecificationId" not in context
    assert context["region"] == "US"
    assert context["vendor"] == "ACME"

    empty_order, empty_product_order = _capability_order(customer="", product_spec="")
    empty_soi = empty_order["serviceOrderItem"][0]
    empty_context = plan_builder.order_context(
        empty_order, empty_product_order, empty_soi
    )
    assert "customerId" not in empty_context
    assert "productSpecificationId" not in empty_context


# --------------------------------------------------------------------------
# Fakes and fixtures for resolution
# --------------------------------------------------------------------------

ADAPTER_ACME = ADAPTER_ID
RULE_ACME = RULE_ID
ADAPTER_BETA = "2b3c4d5e-0000-4000-8000-000000000004"
RULE_BETA = "3c4d5e6f-0000-4000-8000-000000000005"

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

FIXED_INSTANT = datetime(2026, 12, 20, 10, 0, 0, 123456, tzinfo=UTC)
FIXED_INSTANT_TEXT = "2026-12-20T10:00:00.123456Z"

OutcomeFactory = Callable[[dict[str, str], str], ResolutionOutcome]


def _instant_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _automated_outcome(
    capability: str,
    instant: str,
    *,
    adapter_id: str = ADAPTER_ID,
    routing_rule_id: str = RULE_ID,
    system_id: str = SYSTEM_ID,
    operation: str = "activateService",
    completion_mode: str | None = "callback",
) -> ResolutionOutcome:
    return ResolutionOutcome(
        capability=capability,
        instant=instant,
        resolved_at=instant,
        adapter_kind="automated",
        adapter_id=adapter_id,
        routing_rule_id=routing_rule_id,
        routing_rule_version=2,
        system_id=system_id,
        operation=operation,
        completion_mode=completion_mode,
    )


def _manual_outcome(capability: str, instant: str) -> ResolutionOutcome:
    return ResolutionOutcome(
        capability=capability,
        instant=instant,
        resolved_at=instant,
        adapter_kind="manual",
    )


class FakeHubClient:
    """The resolution seam fake (design §13): records calls and returns a
    scripted outcome per capability — a ``ResolutionOutcome`` or a factory
    ``(context, instant) -> ResolutionOutcome``. An unlisted capability falls
    back to manual; ``raises`` injects an error on every call."""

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
            return _manual_outcome(capability, instant)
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
    """Emulates the task 3.4 extended ``repository.insert_item`` signature (the
    eight pinned routing columns) and records the pinned values per inserted
    item; delegates the row write to the delivered ``insert_item`` (task 3.4
    extends ``repository.insert_item`` to persist these columns)."""

    def __init__(self, original: Callable[..., str]) -> None:
        self._original = original
        self.calls: list[dict[str, Any]] = []

    def __call__(self, conn: Any, **kwargs: Any) -> str:
        pinned = {key: kwargs.pop(key, None) for key in _PINNED_KEYS}
        self.calls.append(
            {
                "step_id": kwargs.get("step_id"),
                "site_id": kwargs.get("site_id"),
                "service_order_item_id": kwargs.get("service_order_item_id"),
                "pinned": pinned,
            }
        )
        return self._original(conn, **kwargs)


@pytest.fixture(autouse=True)
def insert_item_spy(monkeypatch: pytest.MonkeyPatch) -> RecordingInsertItem:
    spy = RecordingInsertItem(repository.insert_item)
    monkeypatch.setattr(repository, "insert_item", spy)
    return spy


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> type[datetime]:
    class FixedClock(datetime):
        now_calls = 0

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            cls.now_calls += 1
            return FIXED_INSTANT

    monkeypatch.setattr(plan_builder, "datetime", FixedClock)
    return FixedClock


def _capability_step(
    step_id: str,
    capability: str,
    *,
    depends_on: list[str] | None = None,
    ponr: bool = False,
) -> dict[str, Any]:
    return {
        "id": step_id,
        "kind": "callSystem",
        "capability": capability,
        "dependsOn": depends_on or [],
        "retryPolicy": RETRY,
        "timeout": "P10D",
        "ponr": ponr,
    }


def _two_capability_steps() -> list[dict[str, Any]]:
    return [
        _capability_step("activate", CAPABILITY),
        _capability_step("provision", MANUAL_CAPABILITY),
    ]


def _per_site_capability_steps() -> list[dict[str, Any]]:
    return [
        _capability_step("activate", CAPABILITY),
        _capability_step("provision", MANUAL_CAPABILITY),
        {
            "id": "per-site",
            "kind": "fanOut",
            "repeats": ["activate"],
            "dependsOn": [],
            "retryPolicy": RETRY,
            "timeout": "P10D",
            "ponr": False,
        },
    ]


def _seed_capability_pattern(
    catalog: Any, steps: list[dict[str, Any]], *, version: int = 1
) -> None:
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=version, steps=steps)


# --------------------------------------------------------------------------
# Pinning: automated, manual and fixed-system items
# --------------------------------------------------------------------------


def test_automated_capability_pins_resolved_routing(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Spec scenario "An automated capability call resolves by order context":
    the item records the capability, automated adapter kind, adapter/rule id,
    system id and operation, and the resolution instant as resolved_at."""
    _seed_capability_pattern(
        catalog, [_capability_step("activate", CAPABILITY, ponr=True)]
    )
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-cap"
    )

    assert result.created is True
    assert len(hub.calls) == 1
    call = hub.calls[0]
    assert call["capability"] == CAPABILITY
    assert call["context"] == {
        "customerId": "cust-1",
        "productSpecificationId": "ps-sdwan-100",
        "region": "US",
        "vendor": "ACME",
    }
    assert len(insert_item_spy.calls) == 1
    pinned = insert_item_spy.calls[0]["pinned"]
    assert pinned["capability_name"] == CAPABILITY
    assert pinned["adapter_kind"] == "automated"
    assert pinned["adapter_id"] == ADAPTER_ID
    assert pinned["routing_rule_id"] == RULE_ID
    assert pinned["resolved_system_id"] == SYSTEM_ID
    assert pinned["resolved_operation"] == "activateService"
    assert pinned["resolved_completion_mode"] == "callback"
    assert pinned["resolved_at"] is not None
    assert _instant_text(pinned["resolved_at"]) == call["instant"]


def test_manual_fallback_pins_manual_kind_without_adapter_ids(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Spec scenario "A capability with no matching route becomes a manual
    task" (resolution side): manual outcome pins capability_name and
    adapter_kind manual with no adapter/rule/system/operation ids."""
    _seed_capability_pattern(
        catalog, [_capability_step("provision", MANUAL_CAPABILITY)]
    )
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    hub = install_hub()

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-manual"
    )

    assert result.created is True
    assert len(hub.calls) == 1
    assert hub.calls[0]["capability"] == MANUAL_CAPABILITY
    pinned = insert_item_spy.calls[0]["pinned"]
    assert pinned["capability_name"] == MANUAL_CAPABILITY
    assert pinned["adapter_kind"] == "manual"
    assert pinned["adapter_id"] is None
    assert pinned["routing_rule_id"] is None
    assert pinned["resolved_system_id"] is None
    assert pinned["resolved_operation"] is None
    assert pinned["resolved_completion_mode"] is None
    assert pinned["resolved_at"] is not None
    assert _instant_text(pinned["resolved_at"]) == hub.calls[0]["instant"]


def test_fixed_system_items_pin_all_null_and_make_no_calls(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
    three_step_pattern: Any,
    three_step_order: Any,
) -> None:
    """Spec scenario "Fixed-system call steps keep working unchanged": every
    fixed-system item pins all routing columns null, with no resolution call.
    The one product-order read supplies the four dates."""
    hub = install_hub()

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-fixed"
    )

    assert result.created is True
    assert len(result.items) == 3
    assert len(insert_item_spy.calls) == 3
    for call in insert_item_spy.calls:
        assert call["pinned"] == {key: None for key in _PINNED_KEYS}
    assert hub.calls == []
    assert product_ordering.calls == [PRODUCT_ORDER_ID]


def test_product_order_is_read_once_when_capability_steps_exist(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """One product-ordering read per plan build when capability steps exist."""
    _seed_capability_pattern(catalog, _two_capability_steps())
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    install_hub()

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-po-once"
    )

    assert result.created is True
    assert product_ordering.calls == [PRODUCT_ORDER_ID]


def test_product_order_is_read_once_without_capability_steps(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
    three_step_pattern: Any,
    three_step_order: Any,
) -> None:
    hub = install_hub()
    plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-no-po"
    )
    # add-four-date-model: every build needs the order's dates, once.
    assert product_ordering.calls == [PRODUCT_ORDER_ID]
    assert hub.calls == []


# --------------------------------------------------------------------------
# Instant, dedupe, pre-check and context selection
# --------------------------------------------------------------------------


def test_one_resolution_instant_is_captured_and_used_for_every_call(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
    frozen_clock: type[datetime],
) -> None:
    """One ``resolution_instant = now(UTC)`` is captured per build and passed
    as ``instant`` to every resolution call and persisted as ``resolved_at``."""
    _seed_capability_pattern(catalog, _two_capability_steps())
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(
                CAPABILITY, instant, operation="activateService"
            ),
            MANUAL_CAPABILITY: lambda ctx, instant: _automated_outcome(
                MANUAL_CAPABILITY,
                instant,
                adapter_id="2b3c4d5e-0000-4000-8000-000000000007",
                routing_rule_id="3c4d5e6f-0000-4000-8000-000000000008",
                operation="provisionDevice",
            ),
        }
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-instant"
    )

    assert result.created is True
    assert frozen_clock.now_calls == 1
    assert len(hub.calls) == 2
    assert {call["instant"] for call in hub.calls} == {FIXED_INSTANT_TEXT}
    assert len(insert_item_spy.calls) == 2
    for call in insert_item_spy.calls:
        assert call["pinned"]["resolved_at"] == FIXED_INSTANT


def test_identical_capability_and_context_resolve_once(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Spec scenario "Multi-site fan-out" + dedupe: per-site instances sharing
    ``(capability, context)`` call the hub once; a different capability calls
    again."""
    _seed_capability_pattern(catalog, _per_site_capability_steps())
    order, product_order = _capability_order(
        sites=["site-a", "site-b", "site-c"], vendor="ACME"
    )
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-dedupe"
    )

    assert result.created is True
    assert len(hub.calls) == 2
    assert {call["capability"] for call in hub.calls} == {
        CAPABILITY,
        MANUAL_CAPABILITY,
    }
    assert sum(1 for call in hub.calls if call["capability"] == CAPABILITY) == 1
    activate_calls = [
        call for call in insert_item_spy.calls if call["step_id"] == "activate"
    ]
    assert len(activate_calls) == 3
    assert {call["site_id"] for call in activate_calls} == {
        "site-a",
        "site-b",
        "site-c",
    }
    for call in activate_calls:
        pinned = call["pinned"]
        assert pinned["capability_name"] == CAPABILITY
        assert pinned["adapter_kind"] == "automated"
        assert pinned["adapter_id"] == ADAPTER_ID
        assert pinned["routing_rule_id"] == RULE_ID


def test_order_context_selects_between_vendor_adapters(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Spec scenario "Order context selects between vendor adapters": two
    items whose vendor differs resolve to different adapters."""
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    item_acme = service_order_item(
        item_id="soi-acme",
        spec_id=SPEC_ID,
        characteristics={"country": "US", "vendor": "ACME"},
    )
    item_acme["productOrderItemId"] = "poi-1"
    item_beta = service_order_item(
        item_id="soi-beta",
        spec_id=SPEC_ID,
        characteristics={"country": "US", "vendor": "BETA"},
    )
    item_beta["productOrderItemId"] = "poi-1"
    order = service_order(
        items=[item_acme, item_beta],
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
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order

    def _by_vendor(context: dict[str, str], instant: str) -> ResolutionOutcome:
        if context["vendor"] == "ACME":
            return _automated_outcome(
                CAPABILITY, instant, adapter_id=ADAPTER_ACME, routing_rule_id=RULE_ACME
            )
        return _automated_outcome(
            CAPABILITY, instant, adapter_id=ADAPTER_BETA, routing_rule_id=RULE_BETA
        )

    hub = install_hub(outcomes={CAPABILITY: _by_vendor})

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-vendor"
    )

    assert result.created is True
    assert len(hub.calls) == 2
    assert {call["context"]["vendor"] for call in hub.calls} == {"ACME", "BETA"}
    pinned_by_item = {
        call["service_order_item_id"]: call["pinned"] for call in insert_item_spy.calls
    }
    assert pinned_by_item["soi-acme"]["adapter_id"] == ADAPTER_ACME
    assert pinned_by_item["soi-acme"]["routing_rule_id"] == RULE_ACME
    assert pinned_by_item["soi-beta"]["adapter_id"] == ADAPTER_BETA
    assert pinned_by_item["soi-beta"]["routing_rule_id"] == RULE_BETA


def test_identical_context_resolves_to_the_same_adapter(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Spec scenario "Identical context resolves to the same adapter"."""
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    product_order = {
        "id": PRODUCT_ORDER_ID,
        "productOrderItem": [
            {
                "id": "poi-1",
                "product": {"productSpecification": {"id": "ps-sdwan-100"}},
            }
        ],
    }
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    for order_id, item_id in (("so-order-1", "soi-1"), ("so-order-2", "soi-2")):
        order, _ = _capability_order(
            service_order_id=order_id,
            item_id=item_id,
            product_order_id=PRODUCT_ORDER_ID,
        )
        upstream.orders[order_id] = order
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )

    first = plan_builder.build_plan_for_service_order(
        "so-order-1", correlation_id="corr-one"
    )
    second = plan_builder.build_plan_for_service_order(
        "so-order-2", correlation_id="corr-two"
    )

    assert first.created is True and second.created is True
    p1 = insert_item_spy.calls[0]["pinned"]
    p2 = insert_item_spy.calls[1]["pinned"]
    for key in (
        "capability_name",
        "adapter_kind",
        "adapter_id",
        "routing_rule_id",
        "resolved_system_id",
        "resolved_operation",
        "resolved_completion_mode",
    ):
        assert p1[key] == p2[key]
    assert len(hub.calls) == 2


def test_duplicate_trigger_returns_original_plan_with_zero_hub_calls(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Pre-check (design §5.2): a duplicate trigger returns the original plan
    with zero additional resolution, upstream/catalog/product reads or
    publish."""
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )

    first = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-first"
    )
    assert first.created is True
    assert len(hub.calls) == 1

    counts = (
        len(upstream.calls),
        len(catalog.spec_calls),
        len(product_ordering.calls),
        len(publisher.published),
        len(insert_item_spy.calls),
    )

    second = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-second"
    )

    assert second.created is False
    assert second.plan["id"] == first.plan["id"]
    assert len(hub.calls) == 1
    assert (
        len(upstream.calls),
        len(catalog.spec_calls),
        len(product_ordering.calls),
        len(publisher.published),
        len(insert_item_spy.calls),
    ) == counts
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert len(dsql.tables.get("orchestration_outbox", [])) == 1


def test_existing_plan_precheck_returns_original_with_zero_hub_calls(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    seed_plan(dsql, plan_id=PLAN_ID)
    hub = install_hub()

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-existing"
    )

    assert result.created is False
    assert result.plan["id"] == PLAN_ID
    assert hub.calls == []
    assert product_ordering.calls == []
    assert upstream.calls == []
    assert catalog.spec_calls == []
    assert insert_item_spy.calls == []
    assert publisher.published == []
    assert dsql.tables.get("orchestration_outbox", []) == []


# --------------------------------------------------------------------------
# F-3 integration: invalid context value omitted, item still resolves
# --------------------------------------------------------------------------


def test_overlong_vendor_is_omitted_and_the_item_still_resolves(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    order, product_order = _capability_order(vendor="v" * 257, country="US")
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-f3"
    )

    assert result.created is True
    assert hub.calls[0]["context"] == {
        "customerId": "cust-1",
        "productSpecificationId": "ps-sdwan-100",
        "region": "US",
    }
    pinned = insert_item_spy.calls[0]["pinned"]
    assert pinned["adapter_kind"] == "automated"
    assert pinned["adapter_id"] == ADAPTER_ID


# --------------------------------------------------------------------------
# Error paths
# --------------------------------------------------------------------------


def _assert_nothing_stored(
    dsql: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
) -> None:
    assert dsql.tables.get("orchestration_plan", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert insert_item_spy.calls == []


def test_unregistered_capability_is_400_naming_it_with_no_plan_outbox_or_event(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """Spec scenario "The synchronous trigger rejects an unregistered
    capability with a 400": TMF 400 UnknownCapability naming the capability,
    raised before the transaction (no plan, no outbox row, no published event).
    """
    _seed_capability_pattern(
        catalog, [_capability_step("activate", "teleportCustomer")]
    )
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    hub = install_hub(
        raises=TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownCapability",
            message=(
                "capability 'teleportCustomer' is not registered in the integration hub"
            ),
        )
    )

    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-unknown"
        )

    error = excinfo.value
    assert error.kind == TmfErrorKind.VALIDATION
    assert error.code == "400"
    assert error.reason == "UnknownCapability"
    assert error.message is not None
    assert "teleportCustomer" in error.message
    assert len(hub.calls) == 1
    assert hub.calls[0]["capability"] == "teleportCustomer"
    _assert_nothing_stored(dsql, publisher, insert_item_spy)


def test_hub_outage_maps_to_503_dependency_unavailable(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    install_hub(
        raises=TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="DependencyUnavailable",
            message="Integration hub resolution is unavailable; retry the trigger",
        )
    )

    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-timeout"
        )

    error = excinfo.value
    assert error.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert error.reason == "DependencyUnavailable"
    assert error.code == "503"
    _assert_nothing_stored(dsql, publisher, insert_item_spy)


def test_hub_query_rejected_is_400_invalid_input(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    install_hub(
        raises=TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="resolution query rejected by the integration hub",
        )
    )

    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-invalid"
        )

    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert excinfo.value.code == "400"
    _assert_nothing_stored(dsql, publisher, insert_item_spy)


def test_automated_resolution_without_completion_mode_is_400_unknown_reference(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """An automated result missing completionMode (the bound operation was
    removed by a later system patch) is a permanent 400 UnknownReference naming
    adapter/system/operation — nothing stored or published."""
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    order, product_order = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders[PRODUCT_ORDER_ID] = product_order
    install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(
                CAPABILITY, instant, completion_mode=None
            )
        }
    )

    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-mode"
        )

    error = excinfo.value
    assert error.kind == TmfErrorKind.VALIDATION
    assert error.reason == "UnknownReference"
    assert error.code == "400"
    assert error.message is not None
    assert ADAPTER_ID in error.message
    assert SYSTEM_ID in error.message
    assert "activateService" in error.message
    _assert_nothing_stored(dsql, publisher, insert_item_spy)


def test_product_order_not_found_is_404_and_no_plan(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    product_ordering: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """A missing product order is the delivered permanent 404; no resolution
    proceeds and nothing is stored."""
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    order, _ = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    product_ordering.orders.clear()
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )

    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-po-404"
        )

    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND
    assert hub.calls == []
    _assert_nothing_stored(dsql, publisher, insert_item_spy)


def test_product_order_outage_maps_to_503(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    class _OutageProductOrdering:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_product_order(self, product_order_id: str) -> dict[str, Any]:
            self.calls.append(product_order_id)
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="DependencyUnavailable",
                message="upstream unavailable",
            )

    outage = _OutageProductOrdering()
    deps.set_product_ordering_client(outage)
    _seed_capability_pattern(catalog, [_capability_step("activate", CAPABILITY)])
    order, _ = _capability_order()
    upstream.orders[SERVICE_ORDER_ID] = order
    hub = install_hub(
        outcomes={
            CAPABILITY: lambda ctx, instant: _automated_outcome(CAPABILITY, instant)
        }
    )

    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-po-503"
        )

    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "DependencyUnavailable"
    assert excinfo.value.code == "503"
    assert outage.calls == [PRODUCT_ORDER_ID]
    assert hub.calls == []
    _assert_nothing_stored(dsql, publisher, insert_item_spy)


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


# ==========================================================================
# Site binding at plan creation (bind-plan-items-to-their-site task 1.1)
# ==========================================================================

_SITE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _four_step_non_fan_out_steps() -> list[dict[str, Any]]:
    """The spec's four-step pattern (R1.1) with no per-site fan-out group:
    ``cosmos-activate`` and ``oso-activate`` depend on ``pilot-check`` and
    ``service-live`` depends on ``oso-activate``."""
    return [
        {
            "id": "pilot-check",
            "kind": "manualTask",
            "assigneeRole": "orderOperations",
            "taskType": "pilotCheck",
            "dependsOn": [],
            "retryPolicy": RETRY,
            "timeout": "P3D",
            "ponr": False,
        },
        {
            "id": "cosmos-activate",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "activateService",
            "completionMode": "callback",
            "dependsOn": ["pilot-check"],
            "retryPolicy": RETRY,
            "timeout": "P10D",
            "ponr": False,
        },
        {
            "id": "oso-activate",
            "kind": "callSystem",
            "system": "oso",
            "operation": "activateService",
            "completionMode": "callback",
            "dependsOn": ["pilot-check"],
            "retryPolicy": RETRY,
            "timeout": "P10D",
            "ponr": False,
        },
        {
            "id": "service-live",
            "kind": "callSystem",
            "system": "nrm",
            "operation": "startCharging",
            "completionMode": "sync",
            "dependsOn": ["oso-activate"],
            "retryPolicy": RETRY,
            "timeout": "P3D",
            "ponr": True,
        },
    ]


class _TransactionCounter:
    """A FakeDSQL proxy that counts ``transaction()`` entries and how many of
    them execute an ``INSERT`` (the write transaction)."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.transactions = 0
        self.write_transactions = 0
        self._inserts = 0
        self._in_txn = False

    def execute(self, sql: str, params: Any = None) -> Any:
        if self._in_txn and sql.lstrip().upper().startswith("INSERT"):
            self._inserts += 1
        return self._conn.execute(sql, params)

    def transaction(self) -> Any:
        counter = self

        class _Txn:
            def __enter__(self) -> None:
                counter.transactions += 1
                counter._in_txn = True
                counter._inserts = 0
                self._inner = counter._conn.transaction()
                self._inner.__enter__()

            def __exit__(
                self,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                tb: TracebackType | None,
            ) -> Any:
                counter._in_txn = False
                if counter._inserts:
                    counter.write_transactions += 1
                return self._inner.__exit__(exc_type, exc, tb)

        return _Txn()


class _CountingProvider:
    """Connection provider returning the counting proxy."""

    def __init__(self, conn: _TransactionCounter) -> None:
        self.conn = conn

    def connect(self) -> _TransactionCounter:
        return self.conn


def test_orchestration__plan_item_records_its_site__single_site_order_records_each_items_site(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """Spec scenario "A plan built for single-site service order items records
    each item's site": three single-site service order items and the four-step
    non-fan-out pattern build 12 items — four per site — each recording its
    service order item's site."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_four_step_non_fan_out_steps()
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(item_id="soi-a", spec_id=SPEC_ID, sites=["site-a"]),
            service_order_item(item_id="soi-b", spec_id=SPEC_ID, sites=["site-b"]),
            service_order_item(item_id="soi-c", spec_id=SPEC_ID, sites=["site-c"]),
        ]
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    assert result.created is True
    items = result.items
    assert len(items) == 12
    expected_steps = {
        "pilot-check",
        "cosmos-activate",
        "oso-activate",
        "service-live",
    }
    for soi_id, site in (
        ("soi-a", "site-a"),
        ("soi-b", "site-b"),
        ("soi-c", "site-c"),
    ):
        site_items = [item for item in items if item["service_order_item_id"] == soi_id]
        assert len(site_items) == 4
        assert {item["step_id"] for item in site_items} == expected_steps
        assert {item["site_id"] for item in site_items} == {site}
    per_site: dict[str | None, int] = {}
    for item in items:
        per_site[item["site_id"]] = per_site.get(item["site_id"], 0) + 1
    assert per_site == {"site-a": 4, "site-b": 4, "site-c": 4}


def test_orchestration__plan_item_records_its_site__async_build_and_sync_trigger_record_same_sites(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
) -> None:
    """Spec scenario "The asynchronous build and the synchronous trigger record
    the same sites": the coordinator's async branch builds the plan first; the
    sync trigger submitted afterwards returns the original plan with the same
    recorded sites and creates no second plan."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_four_step_non_fan_out_steps()
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(item_id="soi-a", spec_id=SPEC_ID, sites=["site-a"]),
            service_order_item(item_id="soi-b", spec_id=SPEC_ID, sites=["site-b"]),
            service_order_item(item_id="soi-c", spec_id=SPEC_ID, sites=["site-c"]),
        ]
    )
    first = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-async"
    )
    assert first.created is True
    assert len(first.items) == 12
    assert len(insert_item_spy.calls) == 12
    first_sites = sorted(
        (item["service_order_item_id"], item["step_id"], item["site_id"])
        for item in first.items
    )
    assert {entry[2] for entry in first_sites} == {"site-a", "site-b", "site-c"}

    dsql.violate_unique("INSERT INTO orchestration_plan")
    second = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-sync"
    )

    assert second.created is False
    assert second.plan["id"] == first.plan["id"]
    second_sites = sorted(
        (item["service_order_item_id"], item["step_id"], item["site_id"])
        for item in second.items
    )
    assert second_sites == first_sites
    assert len(insert_item_spy.calls) == 12  # no second insert
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert len(dsql.tables.get("orchestration_outbox", [])) == 1
    assert len(publisher.published) == 1


def test_orchestration__plan_item_records_its_site__fan_out_branch_site_takes_precedence(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """Spec scenario "A fan-out branch site takes precedence over the service
    order item's sites": a multi-site service order item's fan-out members keep
    their branch site, while the join belongs to no branch and its service
    order item names several sites, so it records no site."""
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
    assert len(items) == 5
    activate = {item["site_id"] for item in items if item["step_id"] == "activate"}
    assert activate == {"site-a", "site-b", "site-c"}
    join = next(item for item in items if item["step_id"] == "per-site")
    assert join["site_id"] is None
    notify = next(item for item in items if item["step_id"] == "notify")
    assert notify["site_id"] is None


def test_orchestration__plan_item_records_its_site__single_site_item_under_fan_out_join_records_site(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """A single-site service order item under a pattern with a per-site fan-out
    group: the fan-out member keeps its branch site and the join records the
    service order item's single site (design §1 precedence table)."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=_fan_out_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID, sites=["site-a"])]
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    items = result.items
    assert len(items) == 3
    activate = next(item for item in items if item["step_id"] == "activate")
    join = next(item for item in items if item["step_id"] == "per-site")
    notify = next(item for item in items if item["step_id"] == "notify")
    assert activate["site_id"] == "site-a"
    assert join["site_id"] == "site-a"
    assert notify["site_id"] == "site-a"


def test_orchestration__plan_item_records_its_site__multi_site_item_has_no_site(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """Spec scenario "An item whose service order item names several sites has
    no site": every item of a multi-site service order item under a pattern
    with no per-site fan-out records no site; no site is chosen from the
    three."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_four_step_non_fan_out_steps()
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(sites=["site-a", "site-b", "site-c"], spec_id=SPEC_ID)
        ]
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    assert len(result.items) == 4
    assert {item["site_id"] for item in result.items} == {None}


@pytest.mark.parametrize("empty_place", [False, True])
def test_orchestration__plan_item_records_its_site__no_site_item_has_no_site(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    empty_place: bool,
) -> None:
    """Spec scenario "An item whose service order item names no site has no
    site": the plan is built, every item records no site and no value is
    invented (absent ``place`` and an empty ``place`` list)."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_four_step_non_fan_out_steps()
    )
    soi = service_order_item(spec_id=SPEC_ID, places=[] if empty_place else None)
    assert plan_builder.sites_of(soi) == []
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[soi])

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    assert len(result.items) == 4
    assert {item["site_id"] for item in result.items} == {None}


def test_orchestration__plan_item_records_its_site__duplicate_place_entries_bind_the_site_once(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """A service order item naming the same site twice in different ``place``
    entries (``id`` then ``code``) de-duplicates to one site, so its items
    record ``site-a`` — not treated as "several sites"."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_four_step_non_fan_out_steps()
    )
    soi = service_order_item(
        spec_id=SPEC_ID,
        places=[
            {"id": "site-a", "@type": "GeographicSiteRef"},
            {"code": "site-a"},
        ],
    )
    assert plan_builder.sites_of(soi) == ["site-a"]
    assert plan_builder.site_of(soi) == "site-a"
    upstream.orders[SERVICE_ORDER_ID] = service_order(items=[soi])

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    assert len(result.items) == 4
    assert {item["site_id"] for item in result.items} == {"site-a"}


def test_orchestration__plan_item_records_its_site__fan_out_pattern_with_no_site_item_is_invalid_sample(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """Design §1 precedence table row 9 (delivered): a fan-out pattern with a
    no-site service order item fails 400 ``InvalidSample`` in ``_expand_item``
    before any row is written or any site is bound."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(version=1, steps=_fan_out_steps())
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID)]
    )

    with pytest.raises(TmfApiError) as excinfo:
        plan_builder.build_plan_for_service_order(
            SERVICE_ORDER_ID, correlation_id="corr-1"
        )

    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidSample"
    assert dsql.tables.get("orchestration_plan_item", []) == []
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


def test_orchestration__stored_plans_not_rewritten__duplicate_build_does_not_fill_in_a_missing_site(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    insert_item_spy: RecordingInsertItem,
) -> None:
    """Spec scenario "A duplicate build does not fill in a missing site": a
    plan stored without sites is returned by the pre-check with its items
    still without a site — nothing written, no second plan, no event."""
    seed_plan(dsql, plan_id=PLAN_ID)
    seed_item(dsql, item_id="pi-1", site_id=None, step_id="pilot-check")
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[service_order_item(spec_id=SPEC_ID, sites=["site-a"])]
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    assert result.created is False
    assert result.plan["id"] == PLAN_ID
    assert [item["site_id"] for item in result.items] == [None]
    assert insert_item_spy.calls == []
    assert len(dsql.tables.get("orchestration_plan", [])) == 1
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


def test_orchestration__plan_item_records_its_site__bound_site_rule_precedence() -> (
    None
):
    """The pure rule (ADR-0053 D1): the branch site when the item is a fan-out
    member, else the sole de-duplicated site of its service order item, else
    None — never a site chosen among several, never invented."""
    one_site = {"service": {"place": [{"id": "site-a"}]}}
    many_sites = {
        "service": {"place": [{"id": "site-a"}, {"id": "site-b"}, {"id": "site-c"}]}
    }
    duplicate = {"service": {"place": [{"id": "site-a"}, {"code": "site-a"}]}}

    assert plan_builder.bound_site("site-b", many_sites) == "site-b"
    assert plan_builder.bound_site("site-b", {}) == "site-b"
    assert plan_builder.bound_site("site-a", one_site) == "site-a"
    assert plan_builder.bound_site(None, one_site) == "site-a"
    assert plan_builder.bound_site(None, duplicate) == "site-a"
    assert plan_builder.bound_site(None, many_sites) is None
    assert plan_builder.bound_site(None, {"service": {"place": []}}) is None
    assert plan_builder.bound_site(None, {}) is None


def test_orchestration__plan_item_records_its_site__bind_item_site_is_pure_and_keeps_every_other_field() -> (
    None
):
    """V-3: ``bind_item_site`` returns a new frozen ``PlanItem`` via
    ``dataclasses.replace`` — the expander's item is unchanged and every field
    except ``site_id`` is carried over; the result is either the branch site or
    an element of ``sites_of(soi)`` and matches the validated site grammar."""
    one_site_soi = {"service": {"place": [{"id": "site-a"}]}}
    many_sites_soi = {
        "service": {"place": [{"id": "site-a"}, {"id": "site-b"}, {"id": "site-c"}]}
    }
    document = {"dslVersion": "1.0", "steps": _four_step_non_fan_out_steps()}
    preview = expand(document, Sample.of(["site-a"]))
    original = next(item for item in preview.items if item.item_id == "pilot-check")
    assert original.site_id is None

    bound = plan_builder.bind_item_site(original, one_site_soi)

    assert bound is not original
    assert original.site_id is None  # the frozen expander item is untouched
    assert bound.site_id == "site-a"
    assert bound.site_id in plan_builder.sites_of(one_site_soi)
    assert _SITE_RE.match(bound.site_id or "") is not None
    assert bound.item_id == original.item_id
    assert bound.step_id == original.step_id
    assert bound.kind == original.kind
    assert bound.role == original.role
    assert bound.compensates == original.compensates
    assert bound.depends_on == original.depends_on
    assert bound.ponr == original.ponr
    assert bound.timeout == original.timeout
    assert bound.jeopardy_after == original.jeopardy_after
    assert bound.retry_policy == original.retry_policy
    assert bound.attributes == original.attributes

    # A fan-out member keeps its branch site even though soi names several.
    fan_out_document = {"dslVersion": "1.0", "steps": _fan_out_steps()}
    fan_out_preview = expand(fan_out_document, Sample.of(["site-a", "site-b"]))
    member = next(
        item for item in fan_out_preview.items if item.item_id == "activate@site-b"
    )
    assert member.site_id == "site-b"
    bound_member = plan_builder.bind_item_site(member, many_sites_soi)
    assert bound_member is not member
    assert bound_member.site_id == "site-b"  # the branch site wins
    assert _SITE_RE.match(bound_member.site_id or "") is not None
    assert member.site_id == "site-b"  # unchanged


def test_orchestration__plan_item_records_its_site__build_adds_no_transaction_or_extra_calls(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
    install_hub: Callable[..., FakeHubClient],
) -> None:
    """NFR: the binding is one in-memory comparison per expanded item — the
    build keeps the same three transactions as delivered (the pre-check read,
    the single plan-write transaction that INSERTs and the post-commit outbox
    mark) and makes one service-order read, one product-order read and zero
    hub calls."""
    counter = _TransactionCounter(dsql)
    deps.set_provider(_CountingProvider(counter))
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_four_step_non_fan_out_steps()
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(item_id="soi-a", spec_id=SPEC_ID, sites=["site-a"]),
            service_order_item(item_id="soi-b", spec_id=SPEC_ID, sites=["site-b"]),
            service_order_item(item_id="soi-c", spec_id=SPEC_ID, sites=["site-c"]),
        ]
    )
    hub = install_hub()

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    assert len(result.items) == 12
    # Pre-check read + the one plan-write transaction (the only INSERTing one)
    # + the post-commit outbox mark — no transaction added per item.
    assert counter.write_transactions == 1
    assert counter.transactions == 3
    assert upstream.calls == [SERVICE_ORDER_ID]
    assert product_ordering.calls == [PRODUCT_ORDER_ID]
    assert hub.calls == []


def test_orchestration__stored_plans_not_rewritten__no_update_names_site_id(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any
) -> None:
    """V-9: across a plan build the fake DSQL records no ``UPDATE`` whose SQL
    text names ``site_id`` — the column is written once by ``INSERT``."""
    catalog.spec_refs[SPEC_ID] = PATTERN_ID
    catalog.patterns[PATTERN_ID] = resolved_pattern(
        version=1, steps=_four_step_non_fan_out_steps()
    )
    upstream.orders[SERVICE_ORDER_ID] = service_order(
        items=[
            service_order_item(item_id="soi-a", spec_id=SPEC_ID, sites=["site-a"]),
            service_order_item(item_id="soi-b", spec_id=SPEC_ID, sites=["site-b"]),
        ]
    )

    result = plan_builder.build_plan_for_service_order(
        SERVICE_ORDER_ID, correlation_id="corr-1"
    )

    assert len(result.items) == 8
    updates = [
        sql
        for sql, _params in dsql.executed
        if sql.lstrip().upper().startswith("UPDATE") and "site_id" in sql.lower()
    ]
    assert updates == []
    assert {item["site_id"] for item in result.items} == {"site-a", "site-b"}
