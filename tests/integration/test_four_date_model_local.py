"""Local integration suite: add-four-date-model (task 6.2).

The real product-ordering router, orchestration coordinator, sweeper and
reads, and project-management consumer, projection, evaluator, overrides and
reads run in-process over the contract WSGI harnesses and the services'
in-memory DSQL fakes (no AWS, no network). Deterministic seams: a mutable UTC
clock injected into every service module's ``_now`` and the shared
scheduling-defaults provider; no sleeps.

Covered (each cites its scenario / review-focus item in
``openspec/changes/add-four-date-model/factory/test-report.md``):

- a product-order date change flows to orchestration plan items and
  project-management site services/milestones with exactly the expected
  events (no second plan);
- slippage recomputation through the coordinator and the PM consumer;
- redelivery changes nothing and duplicates no event;
- the at-risk event the notifications at-risk rule consumes is emitted once;
- a forecast-override round-trip through the PM API (including the
  clear-with-no-active-override no-op);
- single-resource reads are exact at the 2027-02-20 / 2027-02-21 boundary
  while the persisted derived-status filter trails by at most one sweep;
- an orchestration event for an unlinked order item is transient (RF5) and is
  processed once the order links;
- legacy rows with a NULL snapshot are lazily backfilled (orchestration
  sweeper + project-management evaluator).

Run (from the repository root)::

    uv run pytest tests/integration/test_four_date_model_local.py -q
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import orchestration_wsgi as orch  # noqa: E402
import product_ordering_wsgi as po  # noqa: E402
import project_management_wsgi as pm  # noqa: E402

# The harnesses set fake AWS credentials via ``os.environ.setdefault`` at
# import (the ``test_entity_audit_trail_local.py`` precedent): scope the
# pollution to this module so a combined run with the cloud suites keeps
# real credentials for their own calls.
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)

from galaxy_common.events import EventSpec, build_envelope  # noqa: E402
from galaxy_common.observability import use_correlation  # noqa: E402
from galaxy_common.scheduling_config import (  # noqa: E402
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from orchestration import (  # noqa: E402
    coordinator,
    deps as orch_deps,
    plan_builder,
    reads as orch_reads,
    sweeper,
)
from project_management import (  # noqa: E402
    consumer,
    evaluator,
    overrides,
    projection,
    reads as pm_reads,
)

PO_BASE = "/tmf-api/productOrderingManagement/v5"
ORCH_BASE = "/tmf-api/processFlowManagement/v4"
PM_BASE = "/tmf-api/projectManagement/v5"

ACCEPTED = datetime(2027, 1, 15, tzinfo=UTC)
REQUESTED = datetime(2027, 3, 31, tzinfo=UTC)
FALLBACK_BASIS = datetime(2027, 1, 29, tzinfo=UTC)
COMMITTED = datetime(2027, 2, 20, tzinfo=UTC)
BOUNDARY = datetime(2027, 2, 21, tzinfo=UTC)
#: Acceptance date that yields the spec's 2027-02-25 forecast at the 14-day
#: default lead time (2027-02-11 + 14 days).
LATE_ACCEPTANCE = "2027-02-11T00:00:00+00:00"
LATE_FORECAST = datetime(2027, 2, 25, tzinfo=UTC)

SITE_STATE_CHANGE = "galaxy.project-management.SiteStateChangeEvent"
MILESTONE_STATE_CHANGE = "galaxy.project-management.MilestoneStateChangeEvent"
PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE = (
    "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
)
PLAN_ITEM_DATE_CHANGE = "galaxy.orchestration.PlanItemDateChangeEvent"
PLAN_ITEM_STATE_CHANGE = "galaxy.orchestration.PlanItemStateChangeEvent"
PLAN_ITEM_AT_RISK_RAISED = "galaxy.orchestration.PlanItemAtRiskRaisedEvent"
PLAN_ITEM_AT_RISK_CLEARED = "galaxy.orchestration.PlanItemAtRiskClearedEvent"
PLAN_JEOPARDY_RAISED = "galaxy.orchestration.PlanJeopardyRaisedEvent"
PLAN_JEOPARDY_CLEARED = "galaxy.orchestration.PlanJeopardyClearedEvent"

#: Notifications' seeded ENABLED at-risk rule listens on this event type
#: (services/notifications/src/notifications/seed.py) — the orchestration
#: producer emits it exactly once per raise.
NOTIFICATIONS_AT_RISK_EVENT = "PlanItemAtRiskRaisedEvent"

RETRY = {
    "maxAttempts": 3,
    "initialInterval": "PT30S",
    "backoffCoefficient": 2.0,
    "maxInterval": "PT15M",
}


# ===========================================================================
# Deterministic seams
# ===========================================================================


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def set(self, value: datetime) -> None:
        self.now = value


class _Defaults:
    """Mutable scheduling-defaults provider (lead 14 / window 0)."""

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
def scheduling_defaults() -> Iterator[_Defaults]:
    provider = _Defaults()
    set_scheduling_defaults_reader(provider)
    yield provider
    reset_scheduling_defaults_reader()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fixed = _Clock(datetime(2027, 1, 20, tzinfo=UTC))
    for module in (
        coordinator,
        sweeper,
        orch_reads,
        projection,
        overrides,
        pm_reads,
        evaluator,
    ):
        monkeypatch.setattr(module, "_now", lambda: fixed.now, raising=False)
    return fixed


@pytest.fixture(autouse=True)
def _clean_order_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweeper must use the harness's injected product-order client, not
    build a real HTTP client from PRODUCT_ORDERING_BASE_URL."""
    monkeypatch.delenv("PRODUCT_ORDERING_BASE_URL", raising=False)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Iterator[None]:
    yield
    for key in _AWS_ENV_KEYS:
        if os.environ.get(key) == "testing":
            os.environ.pop(key, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Iterator[None]:
    import boto3

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        for table in (
            po.IDEMPOTENCY_TABLE,
            pm.IDEMPOTENCY_TABLE,
            orch.IDEMPOTENCY_TABLE,
        ):
            client.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        yield


def _clear_idempotency() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    for table in (po.IDEMPOTENCY_TABLE, pm.IDEMPOTENCY_TABLE, orch.IDEMPOTENCY_TABLE):
        desc = client.describe_table(TableName=table)["Table"]
        key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
        start_key: dict[str, Any] | None = None
        while True:
            resp = client.scan(
                TableName=table,
                **({"ExclusiveStartKey": start_key} if start_key else {}),
            )
            for item in resp.get("Items", []):
                client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
            start_key = resp.get("LastEvaluatedKey")
            if not start_key:
                break


#: The contract harnesses seed a default projection (an orchestration plan and
#: PM projects/orders/milestones/sites) so their documented example reads
#: answer 200. The integration scenarios build their own world and assert
#: exact event sets, so this module clears those projection rows and keeps only
#: the identity assignments the PM caller scoping needs.
_PM_SEEDED_PROJECTION_TABLES = (
    "project_customer_project",
    "project_site",
    "project_order",
    "project_order_site",
    "project_order_item",
    "project_milestone",
    "project_ra_item",
    "project_task",
    "project_outbox",
)
_ORCH_SEEDED_PROJECTION_TABLES = (
    "orchestration_plan",
    "orchestration_plan_item",
    "orchestration_order_status",
    "orchestration_fallout_task",
    "orchestration_outbox",
)


def _clear_seeded_projection() -> None:
    for table in _PM_SEEDED_PROJECTION_TABLES:
        pm.dsql().tables[table] = []
    for table in _ORCH_SEEDED_PROJECTION_TABLES:
        orch.dsql().tables[table] = []
    po.dsql().tables["product_ordering_outbox"] = []


@pytest.fixture(autouse=True)
def _fresh_harnesses() -> Iterator[None]:
    po.reset_harness()
    orch.reset_harness()
    pm.reset_harness()
    _clear_seeded_projection()
    _clear_idempotency()
    yield


# ===========================================================================
# Helpers: order seeding, world setup, envelope/record building
# ===========================================================================


def _seed_product_order(
    *,
    order_id: str,
    acceptance: str,
    requested: str,
    products: tuple[str, ...],
    dependencies: tuple[tuple[str, str], ...] = (),
) -> dict[str, str]:
    """Seed a product order (and its items/relationships) in the PO DSQL fake.

    Returns the product id → ``product_order_item`` row uuid mapping.
    """
    conn = po.dsql()
    payload = {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": "po-four-date",
            }
        ],
        "place": [{"id": "site-a", "code": "site-a", "name": "Acme HQ"}],
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": "c-1",
                    "name": "Acme Corp",
                },
            }
        ],
    }
    conn.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": "po-four-date",
                "state": "inProgress",
                "category": "enterprise",
                "description": "Four-date integration order",
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": requested,
                "expected_completion_date": None,
                "order_payload": payload,
                "agreement_reference_id": None,
                "agreement_reference_href": None,
                "intake_path": None,
                "contracted_value_validation": None,
                "created_at": acceptance,
                "updated_at": acceptance,
            }
        ],
    )
    item_uuid_by_product: dict[str, str] = {}
    item_rows: list[dict[str, Any]] = []
    for product in products:
        item_uuid = str(uuid.uuid4())
        item_uuid_by_product[product] = item_uuid
        item_rows.append(
            {
                "id": item_uuid,
                "order_id": order_id,
                "item_key": product,
                "action": "add",
                "quantity": 1,
                "product_specification_id": "spec-int-1",
                "product_specification_version": "1",
                "item_payload": {
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": "spec-int-1",
                            "version": "1",
                            "@type": "ProductSpecificationRef",
                        },
                    }
                },
                "installed_base_entry_id": None,
                "installed_base_inventory_type": None,
                "installed_base_source_system": None,
                "installed_base_read_at": None,
                "created_at": acceptance,
            }
        )
    conn.seed("product_order_item", item_rows)
    relationship_rows = [
        {
            "id": str(uuid.uuid4()),
            "order_id": order_id,
            "item_id": item_uuid_by_product[dependent],
            "related_item_id": item_uuid_by_product[prerequisite],
            "relationship_type": "reliesOn",
            "created_at": acceptance,
        }
        for dependent, prerequisite in dependencies
    ]
    if relationship_rows:
        conn.seed("product_order_item_relationship", relationship_rows)
    return item_uuid_by_product


def _single_step_pattern() -> list[dict[str, Any]]:
    return [
        {
            "id": "activate",
            "name": "Service live",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "activateService",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": RETRY,
            "timeout": "P10D",
            "ponr": False,
        }
    ]


@dataclass
class World:
    order_id: str
    service_order_id: str
    plan_id: str
    products: tuple[str, ...]
    item_ids: list[str] = field(default_factory=list)
    items_by_product: dict[str, str] = field(default_factory=dict)
    items_by_step: dict[str, str] = field(default_factory=dict)
    project_id: str | None = None
    milestone_id: str | None = None
    site_id: str | None = None
    site_service_ids: dict[str, str] = field(default_factory=dict)
    #: The envelopes published by the plan build itself (captured before the
    #: setup clears the publisher) — CR-3 asserts the build-time At-Risk raise.
    build_envelopes: list[dict[str, Any]] = field(default_factory=list)


def _fetch_order_resource(order_id: str) -> dict[str, Any]:
    with po.caller_injection():
        result = po.call("GET", f"{PO_BASE}/productOrder/{order_id}")
    assert result.status == 200, result.body
    resource: dict[str, Any] = result.body
    return resource


def _build_world(
    *,
    acceptance: str = "2027-01-15T00:00:00+00:00",
    requested: str = "2027-03-31T00:00:00+00:00",
    products: tuple[str, ...] = ("A",),
    dependencies: tuple[tuple[str, str], ...] = (),
    steps: str = "single",
    ensure_pm: bool = True,
    correlation: str = "corr-build",
    build_now: datetime | None = None,
) -> World:
    """Seed the product order, build the orchestration plan and (optionally)
    ensure the project-management project through the real code paths."""
    order_id = str(uuid.uuid4())
    service_order_id = str(uuid.uuid4())
    _seed_product_order(
        order_id=order_id,
        acceptance=acceptance,
        requested=requested,
        products=products,
        dependencies=dependencies,
    )
    order_resource = _fetch_order_resource(order_id)

    spec_id = orch.SPEC_ID
    pattern_id = orch.PATTERN_ID
    steps_document = (
        orch.default_steps() if steps == "chain3" else _single_step_pattern()
    )
    service_items = []
    for product in products:
        item = orch.service_order_item(
            item_id=f"soi-{product}", spec_id=spec_id, sites=["site-a"]
        )
        item["productOrderItemId"] = product
        service_items.append(item)
    orch.upstream().orders[service_order_id] = orch.service_order(
        service_order_id=service_order_id,
        product_order_id=order_id,
        items=service_items,
        requested_completion_date=requested,
    )
    orch.catalog().spec_refs[spec_id] = pattern_id
    orch.catalog().patterns[pattern_id] = orch.resolved_pattern(
        version=1, steps=steps_document
    )
    orch_deps.get_product_ordering_client().orders[order_id] = order_resource

    pm.order_client().orders[order_id] = order_resource
    pm.party_client().resolved["c-1"] = ("c-1", "Acme Corp")

    result = plan_builder.build_plan_for_service_order(
        service_order_id, correlation_id=correlation, now=build_now
    )
    assert result.created is True
    plan_id = str(result.plan["id"])

    items_by_product: dict[str, str] = {}
    items_by_step: dict[str, str] = {}
    item_ids: list[str] = []
    for item in orch.dsql().tables.get("orchestration_plan_item", []):
        if str(item["plan_id"]) == plan_id:
            item_ids.append(str(item["id"]))
            items_by_step[str(item["step_id"])] = str(item["id"])
            if item.get("product_order_item_id") is not None:
                items_by_product[str(item["product_order_item_id"])] = str(item["id"])

    project_id: str | None = None
    milestone_id: str | None = None
    site_id: str | None = None
    site_service_ids: dict[str, str] = {}
    if ensure_pm:
        with use_correlation("corr-ensure"):
            projection.ensure_project(order_id)
        pm_conn = pm.dsql()
        order_row = next(
            row
            for row in pm_conn.tables.get("project_order", [])
            if str(row.get("order_id")) == order_id
        )
        project_id = str(order_row["customer_project_id"])
        order_row_id = str(order_row["id"])
        milestone_row = next(
            row
            for row in pm_conn.tables.get("project_milestone", [])
            if str(row.get("order_project_id")) == order_row_id
        )
        milestone_id = str(milestone_row["id"])
        site_link = next(
            row
            for row in pm_conn.tables.get("project_order_site", [])
            if str(row.get("order_project_id")) == order_row_id
        )
        site_id = str(site_link["site_id"])
        site_service_ids = {
            str(row["order_item_id"]): str(row["id"])
            for row in pm_conn.tables.get("project_order_item", [])
            if str(row.get("order_project_id")) == order_row_id
        }

    # The setup's own events must not pollute the transition assertions; the
    # build-time envelopes are kept on the World for the CR-3 regression test.
    build_envelopes = list(orch.published_envelopes())
    po.published_envelopes().clear()
    orch.published_envelopes().clear()
    pm.published_envelopes().clear()
    return World(
        order_id=order_id,
        service_order_id=service_order_id,
        plan_id=plan_id,
        products=products,
        item_ids=item_ids,
        items_by_product=items_by_product,
        items_by_step=items_by_step,
        project_id=project_id,
        milestone_id=milestone_id,
        site_id=site_id,
        site_service_ids=site_service_ids,
        build_envelopes=build_envelopes,
    )


def _patch_committed(
    order_id: str,
    committed_iso: str = "2027-02-20T00:00:00Z",
    *,
    correlation: str = "corr-foc-1",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """PATCH the order's committed date as order operations; sync the
    read-back fakes; return the updated resource and the emitted envelopes."""
    with po.caller_injection():
        result = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{order_id}",
            headers={
                "Content-Type": "application/merge-patch+json",
                "X-Correlation-Id": correlation,
            },
            json_body={"expectedCompletionDate": committed_iso},
        )
    assert result.status == 200, result.body
    resource: dict[str, Any] = result.body
    orch_deps.get_product_ordering_client().orders[order_id] = resource
    pm.order_client().orders[order_id] = resource
    envelopes = list(po.published_envelopes())
    po.published_envelopes().clear()
    return resource, envelopes


def _sqs_record(
    envelope: dict[str, Any], consumer_id: str, *, message_id: str | None = None
) -> dict[str, Any]:
    return {
        "messageId": message_id or str(uuid.uuid4()),
        "body": json.dumps({"detail": envelope}),
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": (
            f"arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-{consumer_id}"
        ),
    }


def _deliver_coordinator(
    envelopes: list[dict[str, Any]], queue_suffix: str = "orchestration-po"
) -> list[dict[str, Any]]:
    result = coordinator.handler(
        {"Records": [_sqs_record(env, queue_suffix) for env in envelopes]}, None
    )
    assert result["batchItemFailures"] == []
    published = list(orch.published_envelopes())
    orch.published_envelopes().clear()
    return published


def _deliver_consumer(
    envelopes: list[dict[str, Any]], consumer_id: str = "project-management"
) -> list[dict[str, Any]]:
    result = consumer.handler(
        {"Records": [_sqs_record(env, consumer_id) for env in envelopes]}, None
    )
    assert result["batchItemFailures"] == []
    published = list(pm.published_envelopes())
    pm.published_envelopes().clear()
    return published


def _envelope(
    component: str,
    event_type: str,
    *,
    subject: str,
    order_id: str,
    event: dict[str, Any],
    correlation_id: str = "corr-int-1",
) -> dict[str, Any]:
    prefix = f"galaxy.{component}."
    bare_type = (
        event_type[len(prefix) :] if event_type.startswith(prefix) else event_type
    )
    spec = EventSpec(
        component=component,
        event_type=bare_type,
        subject=subject,
        event=event,
        order_id=order_id,
    )
    return build_envelope(spec, correlation_id=correlation_id)


def _event_names(envelopes: list[dict[str, Any]]) -> Counter[str]:
    return Counter(str(env["type"]).rsplit(".", 1)[-1] for env in envelopes)


def _rows(conn: Any, table: str) -> list[dict[str, Any]]:
    return list(conn.tables.get(table, []))


def _item_row(conn: Any, plan_id: str, item_id: str) -> dict[str, Any]:
    return next(
        row
        for row in _rows(conn, "orchestration_plan_item")
        if str(row["plan_id"]) == plan_id and str(row["id"]) == item_id
    )


def _milestone_row(conn: Any, milestone_id: str) -> dict[str, Any]:
    return next(
        row for row in _rows(conn, "project_milestone") if str(row["id"]) == milestone_id
    )


def _site_row(conn: Any, site_id: str) -> dict[str, Any]:
    return next(row for row in _rows(conn, "project_site") if str(row["id"]) == site_id)


def _site_service_row(conn: Any, service_id: str) -> dict[str, Any]:
    return next(
        row
        for row in _rows(conn, "project_order_item")
        if str(row["id"]) == service_id
    )


def _flow_committed_date(
    world: World,
    clock: _Clock,
    *,
    when: datetime,
    committed_iso: str = "2027-02-20T00:00:00Z",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """PATCH the committed date and flow the one event to both consumers at
    ``when`` (returning the PO, orchestration and PM transition envelopes)."""
    clock.set(when)
    _resource, po_envelopes = _patch_committed(world.order_id, committed_iso)
    orch_envelopes = _deliver_coordinator(po_envelopes, "orchestration-po")
    pm_from_order = _deliver_consumer(po_envelopes, "project-management")
    pm_from_orch = _deliver_consumer(orch_envelopes, "project-management-orch")
    return po_envelopes, orch_envelopes, pm_from_order + pm_from_orch


# ===========================================================================
# 1. The product-order date change flows to orchestration and project-management
# ===========================================================================


def test_product_order_date_change_flows_to_plan_items_and_site_and_milestone(
    clock: _Clock,
) -> None:
    """Spec: "A committed date set on the order flows to items without a
    rebuild" + "A committed date on the order updates the site service and
    milestone" + "A site date change publishes a site state-change event" +
    "A milestone date change publishes a milestone state-change event"."""
    world = _build_world(
        products=("A", "B"),
        dependencies=(("B", "A"),),  # B reliesOn A → B forecast 2027-02-12
        steps="single",
    )
    plan_items = {
        str(row["product_order_item_id"]): row
        for row in _rows(orch.dsql(), "orchestration_plan_item")
        if str(row["plan_id"]) == world.plan_id
    }
    assert plan_items["A"]["forecast_date"] == FALLBACK_BASIS
    assert plan_items["B"]["forecast_date"] == datetime(2027, 2, 12, tzinfo=UTC)
    assert plan_items["A"]["sla_basis_source"] == "leadTimeFallback"
    assert plan_items["A"]["committed_date"] is None

    po_envelopes, orch_envelopes, pm_envelopes = _flow_committed_date(
        world, clock, when=datetime(2027, 1, 20, tzinfo=UTC)
    )

    assert len(po_envelopes) == 1
    assert po_envelopes[0]["type"] == PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE
    assert po_envelopes[0]["subject"] == world.order_id
    assert po_envelopes[0]["orderid"] == world.order_id
    assert po_envelopes[0]["correlationid"] == "corr-foc-1"
    assert (
        po_envelopes[0]["data"]["event"]["productOrder"]["expectedCompletionDate"]
        == "2027-02-20T00:00:00+00:00"
    )

    # Orchestration: one date-change event per affected item, no second plan.
    # B (reliesOn A) was At-Risk at build against the 2027-01-29 fallback
    # basis (its 2027-02-12 forecast is past it); the committed basis
    # 2027-02-20 clears that At-Risk exactly once.
    orch_counts = _event_names(orch_envelopes)
    assert orch_counts["PlanItemDateChangeEvent"] == 2
    assert orch_counts["PlanItemAtRiskClearedEvent"] == 1
    assert set(orch_counts) == {"PlanItemDateChangeEvent", "PlanItemAtRiskClearedEvent"}
    cleared = [
        env for env in orch_envelopes if env["type"] == PLAN_ITEM_AT_RISK_CLEARED
    ]
    assert cleared[0]["subject"] == str(plan_items["B"]["id"])
    assert cleared[0]["data"]["event"]["planItem"]["reason"] == "committed-date-extended"
    for env in orch_envelopes:
        assert env["orderid"] == world.order_id
        assert env["correlationid"] == "corr-foc-1"
    date_changes = [
        env for env in orch_envelopes if env["type"] == PLAN_ITEM_DATE_CHANGE
    ]
    for env in date_changes:
        payload = env["data"]["event"]["planItem"]
        assert payload["committedDate"] == "2027-02-20T00:00:00+00:00"
        assert payload["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
        assert payload["slaBasisSource"] == "committed"
    assert {env["subject"] for env in date_changes} == {
        str(plan_items["A"]["id"]),
        str(plan_items["B"]["id"]),
    }
    plans = [
        row
        for row in _rows(orch.dsql(), "orchestration_plan")
        if str(row["product_order_id"]) == world.order_id
    ]
    assert len(plans) == 1, "no second plan is built for a date change"
    for row in _rows(orch.dsql(), "orchestration_plan_item"):
        if str(row["plan_id"]) != world.plan_id:
            continue
        assert row["committed_date"] == COMMITTED
        assert row["sla_basis_date"] == COMMITTED
        assert row["sla_basis_source"] == "committed"
        assert row["requested_date"] == REQUESTED
        expected_forecast = (
            datetime(2027, 2, 12, tzinfo=UTC)
            if str(row["product_order_item_id"]) == "B"
            else FALLBACK_BASIS
        )
        assert row["forecast_date"] == expected_forecast

    # Project management: one site event and one milestone event, no more.
    pm_counts = _event_names(pm_envelopes)
    assert pm_counts["SiteStateChangeEvent"] == 1
    assert pm_counts["MilestoneStateChangeEvent"] == 1
    assert set(pm_counts) == {"SiteStateChangeEvent", "MilestoneStateChangeEvent"}
    assert {env["subject"] for env in pm_envelopes} == {
        str(world.site_id),
        str(world.milestone_id),
    }

    assert world.milestone_id is not None and world.site_id is not None
    milestone = _milestone_row(pm.dsql(), world.milestone_id)
    assert milestone["committed_date"] == COMMITTED
    assert milestone["sla_basis_date"] == COMMITTED
    assert milestone["sla_basis_source"] == "committed"
    assert milestone["computed_forecast_date"] == datetime(2027, 2, 12, tzinfo=UTC)
    assert milestone["derived_status"] == "onTrack"
    site = _site_row(pm.dsql(), world.site_id)
    assert site["committed_date"] == COMMITTED
    assert site["sla_basis_date"] == COMMITTED
    assert site["sla_basis_source"] == "committed"
    assert site["derived_status"] == "onTrack"

    service_a = _site_service_row(pm.dsql(), world.site_service_ids["A"])
    service_b = _site_service_row(pm.dsql(), world.site_service_ids["B"])
    assert service_a["committed_date"] == COMMITTED
    assert service_a["sla_basis_source"] == "committed"
    assert service_a["computed_forecast_date"] == FALLBACK_BASIS
    assert service_b["computed_forecast_date"] == datetime(2027, 2, 12, tzinfo=UTC)

    with pm.caller_injection():
        pm.set_caller(pm.ADMIN_CALLER)
        read = pm.call("GET", f"{PM_BASE}/milestone/{world.milestone_id}")
    assert read.status == 200, read.body
    assert read.body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert read.body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert read.body["slaBasisSource"] == "committed"
    assert read.body["forecastDate"] == "2027-02-12T00:00:00+00:00"
    assert read.body["derivedStatus"] == "onTrack"


# ===========================================================================
# 2. Slippage recomputation
# ===========================================================================


def test_slippage_recomputation_recomputes_downstream_forecasts_and_emits_events(
    clock: _Clock,
) -> None:
    """Spec: "A late completion recomputes downstream forecasts" (PM) and
    "A late completion recomputes every downstream forecast" (orchestration).

    Products A, B (reliesOn A) and independent C; A completes 2027-02-20.
    Orchestration: B's forecast recomputes to 2027-03-06 (A's actual + 14),
    C stays 2027-01-29, one date-change and one at-risk event for B.
    Project management: A records the actual date, B and the site/milestone
    forecasts become 2027-03-06, C stays 2027-01-29, one site event and one
    milestone event."""
    world = _build_world(
        products=("A", "B", "C"),
        dependencies=(("B", "A"),),
        steps="single",
    )
    # Committed date first, at 2027-01-20.
    _flow_committed_date(world, clock, when=datetime(2027, 1, 20, tzinfo=UTC))

    actual = datetime(2027, 2, 20, 0, 0, tzinfo=UTC)
    conn = orch.dsql()
    a_item_id = world.items_by_product["A"]
    a_row = _item_row(conn, world.plan_id, a_item_id)
    a_row["state"] = "completed"
    a_row["actual_date"] = actual
    a_row["forecast_date"] = actual
    a_row["derived_status"] = "complete"
    a_row["at_risk"] = False
    a_row["overdue"] = False
    a_row["step_timer_jeopardy"] = False
    a_row["slippage_jeopardy"] = False
    a_row["hold_jeopardy"] = False
    a_row["fallout_jeopardy"] = False
    a_row["jeopardy"] = False
    a_row["jeopardy_reason"] = None

    clock.set(actual)
    state_change = _envelope(
        "orchestration",
        PLAN_ITEM_STATE_CHANGE,
        subject=a_item_id,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": a_item_id,
                "planId": world.plan_id,
                "state": "completed",
            }
        },
        correlation_id="corr-complete-A",
    )
    orch_events = _deliver_coordinator([state_change], "orchestration-self")
    orch_counts = _event_names(orch_events)

    b_item_id = world.items_by_product["B"]
    c_item_id = world.items_by_product["C"]
    date_changes_for_b = [
        env
        for env in orch_events
        if env["type"] == PLAN_ITEM_DATE_CHANGE and env["subject"] == b_item_id
    ]
    assert len(date_changes_for_b) == 1, orch_counts
    assert (
        date_changes_for_b[0]["data"]["event"]["planItem"]["forecastDate"]
        == "2027-03-06T00:00:00+00:00"
    )
    assert date_changes_for_b[0]["correlationid"] == "corr-complete-A"
    assert orch_counts["PlanItemAtRiskRaisedEvent"] == 1
    assert orch_counts[NOTIFICATIONS_AT_RISK_EVENT] == 1
    assert {
        env["subject"]
        for env in orch_events
        if env["type"] == PLAN_ITEM_AT_RISK_RAISED
    } == {b_item_id}

    assert _item_row(conn, world.plan_id, a_item_id)["actual_date"] == actual
    assert _item_row(conn, world.plan_id, b_item_id)["forecast_date"] == datetime(
        2027, 3, 6, tzinfo=UTC
    )
    assert _item_row(conn, world.plan_id, c_item_id)["forecast_date"] == FALLBACK_BASIS

    # PM side: the item execution's PlanItemDateChangeEvent carries the actual
    # date for A → A's actual recorded, B/site/milestone forecast 2027-03-06.
    a_date_change = _envelope(
        "orchestration",
        PLAN_ITEM_DATE_CHANGE,
        subject=a_item_id,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": a_item_id,
                "planId": world.plan_id,
                "productOrderItemId": "A",
                "requestedDate": "2027-03-31T00:00:00+00:00",
                "committedDate": "2027-02-20T00:00:00+00:00",
                "forecastDate": "2027-02-20T00:00:00+00:00",
                "actualDate": "2027-02-20T00:00:00+00:00",
                "slaBasisDate": "2027-02-20T00:00:00+00:00",
                "slaBasisSource": "committed",
                "derivedStatus": "complete",
            }
        },
        correlation_id="corr-complete-A",
    )
    pm_events = _deliver_consumer([a_date_change], "project-management-orch")
    pm_counts = _event_names(pm_events)
    assert pm_counts["SiteStateChangeEvent"] == 1
    assert pm_counts["MilestoneStateChangeEvent"] == 1
    assert set(pm_counts) == {"SiteStateChangeEvent", "MilestoneStateChangeEvent"}

    # The coordinator's B date-change event recomputes nothing new in PM.
    assert _deliver_consumer(date_changes_for_b, "project-management-orch") == []

    assert world.milestone_id is not None and world.site_id is not None
    milestone = _milestone_row(pm.dsql(), world.milestone_id)
    assert milestone["computed_forecast_date"] == datetime(2027, 3, 6, tzinfo=UTC)
    assert milestone["derived_status"] == "atRisk"
    site = _site_row(pm.dsql(), world.site_id)
    assert site["computed_forecast_date"] == datetime(2027, 3, 6, tzinfo=UTC)
    assert site["derived_status"] == "atRisk"

    service_a = _site_service_row(pm.dsql(), world.site_service_ids["A"])
    service_b = _site_service_row(pm.dsql(), world.site_service_ids["B"])
    service_c = _site_service_row(pm.dsql(), world.site_service_ids["C"])
    assert service_a["actual_date"] == actual
    assert service_a["derived_status"] == "complete"
    assert service_b["computed_forecast_date"] == datetime(2027, 3, 6, tzinfo=UTC)
    assert service_b["derived_status"] == "atRisk"
    assert service_c["computed_forecast_date"] == FALLBACK_BASIS
    assert service_c["derived_status"] == "onTrack"


# ===========================================================================
# 3. Redelivery changes nothing and duplicates no event
# ===========================================================================


def test_redelivered_events_change_nothing_and_duplicate_no_event(
    clock: _Clock,
) -> None:
    """Spec: "A redelivered event publishes no date-change event",
    "Redelivered events do not change or duplicate forecasts" and
    "A redelivered event does not duplicate announcements"."""
    world = _build_world(products=("A",), steps="single")
    clock.set(datetime(2027, 1, 20, tzinfo=UTC))
    po_envelopes, orch_envelopes, pm_envelopes = _flow_committed_date(
        world, clock, when=datetime(2027, 1, 20, tzinfo=UTC)
    )
    assert len(orch_envelopes) == 1
    assert _event_names(pm_envelopes)["MilestoneStateChangeEvent"] == 1

    # Redeliver the product-order event to the coordinator: dedupe claim → no
    # new event and no changed item.
    item = _item_row(orch.dsql(), world.plan_id, world.items_by_product["A"])
    before = dict(item)
    assert _deliver_coordinator(po_envelopes, "orchestration-po") == []
    assert _item_row(orch.dsql(), world.plan_id, world.items_by_product["A"]) == before

    # Redeliver the product-order event to the PM consumer: dedupe → no event,
    # outbox row count unchanged.
    pm_conn = pm.dsql()
    outbox_before = len(_rows(pm_conn, "project_outbox"))
    assert world.milestone_id is not None
    milestone_before = dict(_milestone_row(pm_conn, world.milestone_id))
    assert _deliver_consumer(po_envelopes, "project-management") == []
    assert len(_rows(pm_conn, "project_outbox")) == outbox_before
    assert _milestone_row(pm_conn, world.milestone_id) == milestone_before

    # An orchestration date-change event with an actual date is applied once;
    # its redelivery changes nothing and duplicates no event.
    a_item_id = world.items_by_product["A"]
    date_change = _envelope(
        "orchestration",
        PLAN_ITEM_DATE_CHANGE,
        subject=a_item_id,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": a_item_id,
                "planId": world.plan_id,
                "productOrderItemId": "A",
                "actualDate": "2027-02-10T00:00:00+00:00",
            }
        },
        correlation_id="corr-redeliver",
    )
    first = _deliver_consumer([date_change], "project-management-orch")
    assert _event_names(first)["MilestoneStateChangeEvent"] == 1
    outbox_after_first = len(_rows(pm_conn, "project_outbox"))
    milestone_after_first = dict(_milestone_row(pm_conn, world.milestone_id))
    second = _deliver_consumer([date_change], "project-management-orch")
    assert second == []
    assert len(_rows(pm_conn, "project_outbox")) == outbox_after_first
    assert _milestone_row(pm_conn, world.milestone_id) == milestone_after_first


# ===========================================================================
# 4. The at-risk event for notifications is emitted once
# ===========================================================================


def test_at_risk_event_for_notifications_is_emitted_once(clock: _Clock) -> None:
    """Spec: "A forecast past the committed date raises At-Risk" +
    "Repeated evaluation does not republish an already-raised At-Risk".

    Acceptance 2027-02-11 + 14 = forecast 2027-02-25; the committed date
    2027-02-20 makes the forecast strictly past the basis. Exactly one
    ``PlanItemAtRiskRaisedEvent`` (the event the notifications enabled
    at-risk rule listens on) is published; redelivery and the sweeper's
    repeated evaluation publish none."""
    world = _build_world(
        acceptance=LATE_ACCEPTANCE,
        products=("A",),
        steps="single",
        ensure_pm=False,
    )
    at_risk_clock = datetime(2027, 2, 19, tzinfo=UTC)
    clock.set(at_risk_clock)
    _resource, po_envelopes = _patch_committed(world.order_id)
    orch_envelopes = _deliver_coordinator(po_envelopes, "orchestration-po")
    counts = _event_names(orch_envelopes)
    assert counts["PlanItemAtRiskRaisedEvent"] == 1
    assert counts[NOTIFICATIONS_AT_RISK_EVENT] == 1
    assert counts["PlanItemDateChangeEvent"] == 1
    raised = [env for env in orch_envelopes if env["type"] == PLAN_ITEM_AT_RISK_RAISED]
    assert len(raised) == 1
    assert raised[0]["type"] == "galaxy.orchestration.PlanItemAtRiskRaisedEvent"
    assert raised[0]["subject"] == world.items_by_product["A"]
    assert raised[0]["orderid"] == world.order_id
    assert raised[0]["correlationid"] == "corr-foc-1"
    assert raised[0]["data"]["event"]["planItem"]["atRisk"] is True
    assert raised[0]["data"]["event"]["planItem"]["reason"] == "forecast-past-basis"

    item = _item_row(orch.dsql(), world.plan_id, world.items_by_product["A"])
    assert item["at_risk"] is True
    assert item["derived_status"] == "atRisk"
    assert item["forecast_date"] == LATE_FORECAST
    assert item["sla_basis_date"] == COMMITTED
    assert item["slippage_jeopardy"] is True

    # Redelivery of the same event: dedupe → nothing.
    assert _deliver_coordinator(po_envelopes, "orchestration-po") == []
    # Repeated evaluation by the sweeper at the same instant: diff-only →
    # no second PlanItemAtRiskRaisedEvent.
    sweeper_result = sweeper.handler({}, None)
    assert sweeper_result["plansEvaluated"] >= 1
    repeated = orch.published_envelopes()
    orch.published_envelopes().clear()
    assert all(env["type"] != PLAN_ITEM_AT_RISK_RAISED for env in repeated)


# ===========================================================================
# 5. Override round-trip
# ===========================================================================


def test_override_round_trip_updates_status_and_restores_computed_forecast(
    clock: _Clock,
) -> None:
    """Spec: "A PM overrides the forecast with a reason and the status
    updates", "The override survives a recomputation from upstream",
    "Clearing the override restores the computed forecast", "A duplicate
    override submission is idempotent" and review-focus 4 (clear with no
    active override is a 200 no-op that publishes nothing)."""
    world = _build_world(
        acceptance=LATE_ACCEPTANCE,
        products=("A",),
        steps="single",
    )
    # Committed date at 2027-02-19: forecast 2027-02-25 > basis 2027-02-20 →
    # milestone and site atRisk.
    _flow_committed_date(world, clock, when=datetime(2027, 2, 19, tzinfo=UTC))
    assert world.milestone_id is not None and world.site_id is not None
    milestone = _milestone_row(pm.dsql(), world.milestone_id)
    assert milestone["derived_status"] == "atRisk"
    assert milestone["computed_forecast_date"] == LATE_FORECAST
    assert milestone["committed_date"] == COMMITTED
    assert milestone["sla_basis_date"] == COMMITTED

    reason = "vendor confirmed earlier delivery"
    override_body = {
        "forecastDate": "2027-02-05T00:00:00Z",
        "reason": reason,
    }
    with pm.caller_injection(), pm.idempotency_table_env():
        pm.set_caller(pm.PM_CALLER)
        result = pm.call(
            "PUT",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers={
                "Idempotency-Key": "override-1",
                "X-Correlation-Id": "corr-override-1",
            },
            json_body=override_body,
        )
        assert result.status == 200, result.body
        assert result.body["forecastOverridden"] is True
        assert result.body["forecastDate"] == "2027-02-05T00:00:00+00:00"
        assert result.body["computedForecastDate"] == "2027-02-25T00:00:00+00:00"
        assert result.body["derivedStatus"] == "onTrack"
        assert result.body["forecastOverride"]["reason"] == reason
        assert result.body["forecastOverride"]["actor"] == pm.PM_CALLER.subject
        events = list(pm.published_envelopes())
        pm.published_envelopes().clear()
        assert len(events) == 1
        assert events[0]["type"] == MILESTONE_STATE_CHANGE
        assert events[0]["subject"] == str(world.milestone_id)
        assert events[0]["orderid"] == world.order_id
        assert events[0]["correlationid"] == "corr-override-1"
        assert events[0]["data"]["event"]["milestone"]["forecastOverridden"] is True
        assert reason not in json.dumps(events[0])

        row = _milestone_row(pm.dsql(), world.milestone_id)
        assert row["forecast_override_date"] == datetime(2027, 2, 5, tzinfo=UTC)
        assert row["computed_forecast_date"] == LATE_FORECAST
        assert row["derived_status"] == "onTrack"
        assert row["forecast_override_reason"] == reason
        assert row["forecast_override_actor"] == pm.PM_CALLER.subject

        # Duplicate submission with the same key → original result, no event,
        # no second audit entry.
        audit_before = len(_rows(pm.dsql(), "project_audit_record"))
        replay = pm.call(
            "PUT",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers={
                "Idempotency-Key": "override-1",
                "X-Correlation-Id": "corr-override-1",
            },
            json_body=override_body,
        )
        assert replay.status == 200, replay.body
        assert replay.body["forecastDate"] == "2027-02-05T00:00:00+00:00"
        assert pm.published_envelopes() == []
        assert len(_rows(pm.dsql(), "project_audit_record")) == audit_before

        # Upstream recomputation must not drop the override: deliver a date
        # change with actual date and verify the effective forecast stays.
        pm.order_client().orders[world.order_id] = {
            **pm.order_client().orders[world.order_id],
            "expectedCompletionDate": "2027-02-20T00:00:00Z",
        }
        recompute = _deliver_consumer(
            [
                _envelope(
                    "orchestration",
                    PLAN_ITEM_DATE_CHANGE,
                    subject="plan-item-a",
                    order_id=world.order_id,
                    event={
                        "planItem": {
                            "id": "plan-item-a",
                            "planId": world.plan_id,
                            "productOrderItemId": "A",
                        }
                    },
                )
            ],
            "project-management-orch",
        )
        # No effective change: the override held and the status is unchanged.
        assert recompute == []
        assert _milestone_row(pm.dsql(), world.milestone_id)["forecast_override_date"] == (
            datetime(2027, 2, 5, tzinfo=UTC)
        )

        # Clear: restores the computed forecast, recalculates status, audits,
        # and publishes one milestone event.
        cleared = pm.call(
            "DELETE",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers={
                "Idempotency-Key": "override-clear-1",
                "X-Correlation-Id": "corr-override-clear",
            },
        )
        assert cleared.status == 200, cleared.body
        assert cleared.body["forecastOverridden"] is False
        assert cleared.body["forecastDate"] == "2027-02-25T00:00:00+00:00"
        assert cleared.body["derivedStatus"] == "atRisk"
        clear_events = list(pm.published_envelopes())
        pm.published_envelopes().clear()
        assert len(clear_events) == 1
        assert clear_events[0]["type"] == MILESTONE_STATE_CHANGE
        assert clear_events[0]["subject"] == str(world.milestone_id)
        assert clear_events[0]["correlationid"] == "corr-override-clear"
        assert reason not in json.dumps(clear_events[0])
        clear_rows = _rows(pm.dsql(), "project_audit_record")
        latest = clear_rows[-1]
        assert latest["context"]["overrideAction"] == "clear"
        assert latest["context"]["reason"] == reason

        # Review-focus 4: clearing with no active override is a 200 no-op —
        # nothing stored, no audit entry, no event.
        audit_count = len(_rows(pm.dsql(), "project_audit_record"))
        noop = pm.call(
            "DELETE",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers={
                "Idempotency-Key": "override-clear-2",
                "X-Correlation-Id": "corr-override-clear-2",
            },
        )
        assert noop.status == 200, noop.body
        assert noop.body["forecastOverridden"] is False
        assert noop.body["forecastDate"] == "2027-02-25T00:00:00+00:00"
        assert pm.published_envelopes() == []
        assert len(_rows(pm.dsql(), "project_audit_record")) == audit_count


# ===========================================================================
# 6. Boundary reads are exact while the persisted filter trails one sweep
# ===========================================================================


def test_single_resource_reads_are_exact_at_the_boundary_while_filter_trails(
    clock: _Clock,
) -> None:
    """Review-focus 1 (spec: "Past the SLA basis an incomplete milestone is
    Overdue, not At-Risk"; orchestration "Overdue is derived and never
    entered").

    At 2027-02-21 00:00:00Z with SLA basis 2027-02-20 the single-resource
    orchestration job read and the PM milestone read already report
    ``overdue`` (not ``atRisk``) and write nothing, while the persisted
    derived-status filter and transition announcements trail by at most one
    sweep."""
    world = _build_world(
        acceptance=LATE_ACCEPTANCE,
        products=("A",),
        steps="single",
    )
    # Set the committed date and persist the At-Risk state at 2027-02-19.
    _flow_committed_date(world, clock, when=datetime(2027, 2, 19, tzinfo=UTC))
    assert world.milestone_id is not None and world.site_id is not None
    item_id = world.items_by_product["A"]
    item = _item_row(orch.dsql(), world.plan_id, item_id)
    assert item["derived_status"] == "atRisk"
    assert item["at_risk"] is True
    assert item["overdue"] is False
    milestone = _milestone_row(pm.dsql(), world.milestone_id)
    assert milestone["derived_status"] == "atRisk"
    assert milestone["sla_basis_date"] == COMMITTED
    assert milestone["computed_forecast_date"] == LATE_FORECAST
    site = _site_row(pm.dsql(), world.site_id)
    assert site["derived_status"] == "atRisk"

    # Advance the clock past the SLA basis to the boundary instant.
    clock.set(BOUNDARY)

    # --- orchestration single-resource read is exact, writes nothing. ---
    orch_outbox_before = len(_rows(orch.dsql(), "orchestration_outbox"))
    with orch.caller_injection():
        job = orch.call("GET", f"{ORCH_BASE}/job/{item_id}")
    assert job.status == 200, job.body
    assert job.body["derivedStatus"] == "overdue"
    assert job.body["overdue"] is True
    assert job.body["atRisk"] is False
    assert job.body["jeopardy"] is False
    assert job.body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert job.body["slaBasisSource"] == "committed"
    # No write: the persisted row is still the pre-boundary At-Risk state.
    persisted = _item_row(orch.dsql(), world.plan_id, item_id)
    assert persisted["derived_status"] == "atRisk"
    assert persisted["at_risk"] is True
    assert persisted["overdue"] is False
    assert len(_rows(orch.dsql(), "orchestration_outbox")) == orch_outbox_before
    assert orch.published_envelopes() == []

    # --- PM single-resource read is exact, writes nothing. ---
    pm_outbox_before = len(_rows(pm.dsql(), "project_outbox"))
    with pm.caller_injection():
        pm.set_caller(pm.ADMIN_CALLER)
        milestone_read = pm.call("GET", f"{PM_BASE}/milestone/{world.milestone_id}")
    assert milestone_read.status == 200, milestone_read.body
    assert milestone_read.body["derivedStatus"] == "overdue"
    assert milestone_read.body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert milestone_read.body["slaBasisSource"] == "committed"
    assert milestone_read.body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert _milestone_row(pm.dsql(), world.milestone_id)["derived_status"] == "atRisk"
    assert len(_rows(pm.dsql(), "project_outbox")) == pm_outbox_before
    assert pm.published_envelopes() == []

    # --- the persisted filter still trails: no overdue match before a sweep. ---
    with pm.caller_injection():
        pm.set_caller(pm.ADMIN_CALLER)
        before_sweep = pm.call(
            "GET", f"{PM_BASE}/milestone?derivedStatus=overdue"
        )
        at_risk_filter = pm.call("GET", f"{PM_BASE}/milestone?derivedStatus=atRisk")
    assert before_sweep.status == 200, before_sweep.body
    assert [row["id"] for row in before_sweep.body] == []
    assert before_sweep.headers["x-total-count"] == "0"
    assert before_sweep.headers["x-result-count"] == "0"
    assert [row["id"] for row in at_risk_filter.body] == [str(world.milestone_id)]

    # --- one PM evaluator sweep persists the transition and announces once. ---
    evaluator.handler({}, None)
    pm_events = list(pm.published_envelopes())
    pm.published_envelopes().clear()
    pm_counts = _event_names(pm_events)
    assert pm_counts["MilestoneStateChangeEvent"] == 1
    assert pm_counts["SiteStateChangeEvent"] == 1
    assert {
        env["subject"]
        for env in pm_events
        if env["type"] == MILESTONE_STATE_CHANGE
    } == {str(world.milestone_id)}
    assert _milestone_row(pm.dsql(), world.milestone_id)["derived_status"] == "overdue"
    assert _site_row(pm.dsql(), world.site_id)["derived_status"] == "overdue"
    with pm.caller_injection():
        pm.set_caller(pm.ADMIN_CALLER)
        after_sweep = pm.call("GET", f"{PM_BASE}/milestone?derivedStatus=overdue")
    assert after_sweep.status == 200, after_sweep.body
    assert [row["id"] for row in after_sweep.body] == [str(world.milestone_id)]
    assert after_sweep.headers["x-total-count"] == "1"
    assert after_sweep.headers["x-result-count"] == "1"

    # --- one orchestration sweeper pass persists overdue and announces once. ---
    sweeper.handler({}, None)
    orch_events = list(orch.published_envelopes())
    orch.published_envelopes().clear()
    orch_counts = _event_names(orch_events)
    assert orch_counts["PlanItemAtRiskClearedEvent"] == 1
    assert orch_counts["PlanJeopardyClearedEvent"] == 1
    assert {
        env["subject"]
        for env in orch_events
        if env["type"] == PLAN_ITEM_AT_RISK_CLEARED
    } == {item_id}
    persisted = _item_row(orch.dsql(), world.plan_id, item_id)
    assert persisted["derived_status"] == "overdue"
    assert persisted["overdue"] is True
    assert persisted["at_risk"] is False
    assert persisted["jeopardy"] is False
    with orch.caller_injection():
        job_after = orch.call("GET", f"{ORCH_BASE}/job/{item_id}")
    assert job_after.status == 200, job_after.body
    assert job_after.body["derivedStatus"] == "overdue"


# ===========================================================================
# 7. An orchestration event for an unlinked order item is transient (RF5)
# ===========================================================================


def test_orchestration_event_for_an_unlinked_order_item_is_transient_and_redelivered(
    clock: _Clock,
) -> None:
    """Review-focus 5 (spec: "An orchestration PlanItem* event arriving at
    project-management before the order's project order item is linked:
    treated as transient (batch item failure, redelivered, never dropped),
    with no partial write")."""
    world = _build_world(products=("A",), steps="single", ensure_pm=False)
    clock.set(datetime(2027, 1, 20, tzinfo=UTC))
    pm.order_client().orders[world.order_id] = _fetch_order_resource(world.order_id)
    pm.party_client().resolved["c-1"] = ("c-1", "Acme Corp")

    a_item_id = world.items_by_product["A"]
    event = _envelope(
        "orchestration",
        PLAN_ITEM_DATE_CHANGE,
        subject=a_item_id,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": a_item_id,
                "planId": world.plan_id,
                "productOrderItemId": "A",
                "actualDate": "2027-02-10T00:00:00+00:00",
                "derivedStatus": "complete",
            }
        },
        correlation_id="corr-unlinked",
    )
    record = _sqs_record(event, "project-management-orch", message_id="unlinked-1")
    result = consumer.handler({"Records": [record]}, None)
    assert result["batchItemFailures"] == [{"itemIdentifier": "unlinked-1"}]
    assert pm.published_envelopes() == []
    assert _rows(pm.dsql(), "project_order") == []
    assert _rows(pm.dsql(), "project_outbox") == []
    assert all(
        str(row.get("order_id")) != world.order_id
        for row in _rows(pm.dsql(), "project_order")
    )

    # Link the order (the create trigger arrives) and redeliver the same
    # message: it is processed and the actual date is recorded.
    with use_correlation("corr-link"):
        projection.ensure_project(world.order_id)
    pm.published_envelopes().clear()
    redelivered = _sqs_record(
        event, "project-management-orch", message_id="unlinked-1"
    )
    result = consumer.handler({"Records": [redelivered]}, None)
    assert result["batchItemFailures"] == []
    order_row = next(
        row
        for row in _rows(pm.dsql(), "project_order")
        if str(row["order_id"]) == world.order_id
    )
    item_row = next(
        row
        for row in _rows(pm.dsql(), "project_order_item")
        if str(row["order_project_id"]) == str(order_row["id"])
        and str(row["order_item_id"]) == "A"
    )
    assert item_row["actual_date"] == datetime(2027, 2, 10, tzinfo=UTC)
    assert item_row["derived_status"] == "complete"


# ===========================================================================
# 7b. Direct-entry refusal helpers (no date-settable command exists)
# ===========================================================================


def test_timer_raised_item_does_not_get_a_second_jeopardy_event(
    clock: _Clock,
) -> None:
    """Spec: "A timer-raised item does not get a second jeopardy event".

    The item is already in jeopardy from its step timer; the date refresh
    recomputes its forecast past the committed basis (a slippage source
    appears) but the effective flag does not flip, so no second
    ``PlanJeopardyRaisedEvent`` is published."""
    world = _build_world(
        acceptance=LATE_ACCEPTANCE,
        products=("A",),
        steps="single",
        ensure_pm=False,
        build_now=datetime(2027, 2, 12, tzinfo=UTC),
    )
    a_item = _item_row(orch.dsql(), world.plan_id, world.items_by_product["A"])
    a_item["step_timer_jeopardy"] = True
    a_item["jeopardy"] = True
    a_item["jeopardy_reason"] = "wait-timeout"
    a_item["jeopardy_raised_at"] = datetime(2027, 2, 12, tzinfo=UTC)

    clock.set(datetime(2027, 2, 19, tzinfo=UTC))
    _resource, po_envelopes = _patch_committed(world.order_id)
    orch_envelopes = _deliver_coordinator(po_envelopes, "orchestration-po")
    counts = _event_names(orch_envelopes)
    assert counts["PlanItemAtRiskRaisedEvent"] == 1
    assert counts.get("PlanJeopardyRaisedEvent", 0) == 0
    assert counts.get("PlanJeopardyClearedEvent", 0) == 0
    row = _item_row(orch.dsql(), world.plan_id, world.items_by_product["A"])
    assert row["jeopardy"] is True
    assert row["step_timer_jeopardy"] is True
    assert row["slippage_jeopardy"] is True
    assert row["derived_status"] == "atRisk"


def test_extending_the_committed_date_clears_overdue(clock: _Clock) -> None:
    """Spec: "Extending the committed date clears Overdue".

    An overdue item whose committed date is extended to 2027-03-10 derives
    ``onTrack`` again (the overdue flag clears)."""
    world = _build_world(
        acceptance=LATE_ACCEPTANCE,
        products=("A",),
        steps="single",
        ensure_pm=False,
        build_now=datetime(2027, 2, 12, tzinfo=UTC),
    )
    # Set the committed date 2027-02-21 and run the sweeper at the boundary so
    # the item is persisted overdue.
    clock.set(datetime(2027, 2, 19, tzinfo=UTC))
    _resource, po_envelopes = _patch_committed(world.order_id)
    _deliver_coordinator(po_envelopes, "orchestration-po")
    clock.set(BOUNDARY)
    sweeper.handler({}, None)
    orch.published_envelopes().clear()
    item_id = world.items_by_product["A"]
    overdue_row = _item_row(orch.dsql(), world.plan_id, item_id)
    assert overdue_row["derived_status"] == "overdue"
    assert overdue_row["overdue"] is True

    # Extend the committed date to 2027-03-10: the overdue clears.
    _resource, po_envelopes = _patch_committed(
        world.order_id,
        "2027-03-10T00:00:00Z",
        correlation="corr-extend",
    )
    orch_envelopes = _deliver_coordinator(po_envelopes, "orchestration-po")
    assert _event_names(orch_envelopes)["PlanItemDateChangeEvent"] == 1
    row = _item_row(orch.dsql(), world.plan_id, item_id)
    assert row["committed_date"] == datetime(2027, 3, 10, tzinfo=UTC)
    assert row["sla_basis_date"] == datetime(2027, 3, 10, tzinfo=UTC)
    assert row["sla_basis_source"] == "committed"
    assert row["overdue"] is False
    assert row["at_risk"] is False
    assert row["derived_status"] == "onTrack"


def test_pm_reads_derive_jeopardy_held_and_rejected_for_held_and_rejected_orders(
    clock: _Clock,
) -> None:
    """Spec: "A held order shows Jeopardy (held)" + "A rejected or failed order
    shows Rejected": the site service and milestone reads derive the order-state
    precedence (jeopardyHeld over overdue/atRisk; rejected over those)."""
    world = _build_world(
        acceptance=LATE_ACCEPTANCE,
        products=("A",),
        steps="single",
        build_now=datetime(2027, 2, 12, tzinfo=UTC),
    )
    clock.set(BOUNDARY)
    assert world.milestone_id is not None and world.site_id is not None
    order_row = next(
        row
        for row in _rows(pm.dsql(), "project_order")
        if str(row["order_id"]) == world.order_id
    )
    with pm.caller_injection():
        pm.set_caller(pm.ADMIN_CALLER)
        for order_state, expected in (
            ("held", "jeopardyHeld"),
            ("rejected", "rejected"),
            ("failed", "rejected"),
        ):
            order_row["order_state"] = order_state
            milestone_read = pm.call(
                "GET", f"{PM_BASE}/milestone/{world.milestone_id}"
            )
            assert milestone_read.status == 200, milestone_read.body
            assert milestone_read.body["derivedStatus"] == expected
            site_read = pm.call("GET", f"{PM_BASE}/projectSite/{world.site_id}")
            assert site_read.status == 200, site_read.body
            assert site_read.body["derivedStatus"] == expected
            services = site_read.body.get("services") or []
            assert services, "the project site carries its site services"
            assert all(
                service["derivedStatus"] == expected for service in services
            )
    assert pm.published_envelopes() == []


# ===========================================================================
# 8. Post-review fix regressions (CR-2 and CR-3)
# ===========================================================================


def test_build_time_at_risk_item_publishes_one_raise_event_and_no_duplicate(
    clock: _Clock,
) -> None:
    """CR-3 regression (spec: "At-Risk is derived from the forecast against the
    SLA basis and announced as events", "Entering At-Risk MUST publish exactly
    one PlanItemAtRiskRaisedEvent").

    Order accepted 2027-01-15 with product B relying on A: B's forecast
    2027-02-12 is past the fallback basis 2027-01-29, so the plan build itself
    starts B At-Risk. The build transaction must publish exactly one
    ``PlanItemAtRiskRaisedEvent`` for B (once-notified notifications rule) and
    the first sweeper evaluation must publish no duplicate."""
    clock.set(datetime(2027, 1, 20, tzinfo=UTC))
    world = _build_world(
        products=("A", "B"),
        dependencies=(("B", "A"),),
        steps="single",
        ensure_pm=False,
        build_now=clock.now,
    )
    counts = _event_names(world.build_envelopes)
    assert counts["PlanItemAtRiskRaisedEvent"] == 1
    raised = [
        env
        for env in world.build_envelopes
        if env["type"] == PLAN_ITEM_AT_RISK_RAISED
    ]
    assert len(raised) == 1
    b_item_id = world.items_by_product["B"]
    assert raised[0]["subject"] == b_item_id
    assert raised[0]["orderid"] == world.order_id
    assert raised[0]["correlationid"] == "corr-build"
    assert raised[0]["data"]["event"]["planItem"]["atRisk"] is True
    assert raised[0]["data"]["event"]["planItem"]["reason"] == "forecast-past-basis"

    b_row = _item_row(orch.dsql(), world.plan_id, b_item_id)
    assert b_row["at_risk"] is True
    assert b_row["derived_status"] == "atRisk"

    # The first sweeper pass evaluates the same state: no duplicate raise.
    sweeper.handler({}, None)
    swept = list(orch.published_envelopes())
    orch.published_envelopes().clear()
    assert all(env["type"] != PLAN_ITEM_AT_RISK_RAISED for env in swept)
    assert _item_row(orch.dsql(), world.plan_id, b_item_id)["at_risk"] is True


def test_revision_added_items_carry_the_order_four_dates_immediately(
    clock: _Clock,
) -> None:
    """CR-2 regression (spec: "Every plan item SHALL expose four dates ... Dates
    MUST follow the order the item fulfills").

    A revision adds product item B and its service order item; the amendment
    inserts the new plan item seeded from the current product order — requested
    2027-03-31, committed 2027-02-20 as the SLA basis (``committed``), forecast
    2027-01-29 and derived status ``onTrack`` — with no misleading date-change
    or At-Risk event."""
    clock.set(datetime(2027, 1, 20, tzinfo=UTC))
    world = _build_world(
        products=("A",),
        steps="single",
        ensure_pm=False,
        build_now=clock.now,
    )
    # The current product order after the revision: committed date 2027-02-20
    # and the added item B; the service order carries the added service item.
    order_resource = _fetch_order_resource(world.order_id)
    order_resource = {
        **order_resource,
        "expectedCompletionDate": "2027-02-20T00:00:00Z",
        "productOrderItem": [
            *order_resource.get("productOrderItem", []),
            {"id": "B", "action": "add"},
        ],
    }
    orch_deps.get_product_ordering_client().orders[world.order_id] = order_resource
    service_order = orch.upstream().orders[world.service_order_id]
    soi_b = orch.service_order_item(
        item_id="soi-B", spec_id=orch.SPEC_ID, sites=["site-a"]
    )
    soi_b["productOrderItemId"] = "B"
    service_order["serviceOrderItem"] = [
        *service_order["serviceOrderItem"],
        soi_b,
    ]

    with orch.caller_injection(), orch.idempotency_table_env():
        result = orch.call(
            "POST",
            f"{ORCH_BASE}/processFlow/{world.plan_id}/amendment",
            headers={"Idempotency-Key": "int-cr2-amend-1"},
            json_body={"revisionRef": "rev-cr2"},
        )
    assert result.status == 200, result.body
    assert result.body["generation"] == 2
    amendment_envelopes = list(orch.published_envelopes())
    orch.published_envelopes().clear()
    amendment_counts = _event_names(amendment_envelopes)
    assert amendment_counts.get("PlanItemDateChangeEvent", 0) == 0
    assert amendment_counts.get("PlanItemAtRiskRaisedEvent", 0) == 0

    added = [
        row
        for row in _rows(orch.dsql(), "orchestration_plan_item")
        if str(row["plan_id"]) == world.plan_id
        and str(row["service_order_item_id"]) == "soi-B"
    ]
    assert len(added) == 1
    row = added[0]
    assert row["product_order_item_id"] == "B"
    assert row["requested_date"] == REQUESTED
    assert row["due_date"] == REQUESTED
    assert row["committed_date"] == COMMITTED
    assert row["forecast_date"] == FALLBACK_BASIS
    assert row["sla_basis_date"] == COMMITTED
    assert row["sla_basis_source"] == "committed"
    assert row["at_risk"] is False
    assert row["overdue"] is False
    assert row["derived_status"] == "onTrack"


# ===========================================================================
# 9. Legacy NULL snapshots are backfilled
# ===========================================================================


def test_legacy_null_snapshots_are_backfilled_by_sweeper_and_evaluator(
    clock: _Clock,
) -> None:
    """Legacy rows with NULL snapshots: the orchestration sweeper's
    reconciliation pass backfills acceptance/lead time/dependencies and the
    item dates from the current order (and repairs a missed committed date),
    while the PM evaluator lazily backfills acceptance from ``created_at`` and
    the current default lead time."""
    clock.set(datetime(2027, 1, 20, tzinfo=UTC))
    world = _build_world(
        products=("A", "B"),
        dependencies=(("B", "A"),),
        steps="single",
        ensure_pm=True,
    )
    orch_conn = orch.dsql()
    plan_row = next(
        row
        for row in _rows(orch_conn, "orchestration_plan")
        if str(row["id"]) == world.plan_id
    )
    plan_row["acceptance_date"] = None
    plan_row["lead_time_days"] = None
    plan_row["product_dependencies"] = None
    for row in _rows(orch_conn, "orchestration_plan_item"):
        if str(row["plan_id"]) != world.plan_id:
            continue
        row["requested_date"] = None
        row["committed_date"] = None
        row["forecast_date"] = None
        row["sla_basis_date"] = None
        row["sla_basis_source"] = None
        row["derived_status"] = None

    # PM legacy order: NULL snapshot columns, created_at as the acceptance
    # anchor, NULL four-date columns on the items/milestone/site.
    pm_conn = pm.dsql()
    pm_order = next(
        row
        for row in _rows(pm_conn, "project_order")
        if str(row["order_id"]) == world.order_id
    )
    pm_order["acceptance_date"] = None
    pm_order["lead_time_days"] = None
    pm_order["expected_completion_date"] = None
    pm_order["product_dependencies"] = None
    pm_order["created_at"] = ACCEPTED
    order_row_id = str(pm_order["id"])
    for row in _rows(pm_conn, "project_order_item"):
        if str(row["order_project_id"]) != order_row_id:
            continue
        for column in (
            "requested_date",
            "committed_date",
            "computed_forecast_date",
            "actual_date",
            "sla_basis_date",
            "sla_basis_source",
            "derived_status",
        ):
            row[column] = None
    for row in _rows(pm_conn, "project_milestone"):
        if str(row["order_project_id"]) != order_row_id:
            continue
        for column in (
            "requested_date",
            "committed_date",
            "computed_forecast_date",
            "actual_date",
            "sla_basis_date",
            "sla_basis_source",
            "derived_status",
        ):
            row[column] = None
    for row in _rows(pm_conn, "project_site"):
        if str(row["id"]) != str(world.site_id):
            continue
        for column in (
            "requested_date",
            "committed_date",
            "computed_forecast_date",
            "actual_date",
            "sla_basis_date",
            "sla_basis_source",
            "site_lead_time_days",
            "derived_status",
        ):
            row[column] = None

    po.published_envelopes().clear()
    orch.published_envelopes().clear()
    pm.published_envelopes().clear()

    # --- orchestration sweeper backfills the NULL snapshot + dates. ---
    sweep = sweeper.handler({}, None)
    orch_events = list(orch.published_envelopes())
    orch.published_envelopes().clear()
    assert sweep["repairs"] >= 1
    assert plan_row["acceptance_date"] == ACCEPTED
    assert plan_row["lead_time_days"] == 14
    deps_value = plan_row["product_dependencies"]
    if isinstance(deps_value, str):
        deps_value = json.loads(deps_value)
    assert deps_value == [
        {"itemId": "B", "dependsOnItemId": "A", "relationshipType": "reliesOn"}
    ]
    items = {
        str(row["product_order_item_id"]): row
        for row in _rows(orch_conn, "orchestration_plan_item")
        if str(row["plan_id"]) == world.plan_id
    }
    assert items["A"]["requested_date"] == REQUESTED
    assert items["A"]["forecast_date"] == FALLBACK_BASIS
    assert items["A"]["sla_basis_date"] == FALLBACK_BASIS
    assert items["A"]["sla_basis_source"] == "leadTimeFallback"
    assert items["A"]["derived_status"] == "onTrack"
    assert items["B"]["forecast_date"] == datetime(2027, 2, 12, tzinfo=UTC)
    assert any(
        env["type"] == PLAN_ITEM_DATE_CHANGE for env in orch_events
    ), "the backfilled dates are announced once"

    # Reconciliation repairs a missed committed-date event (the order read
    # carries the committed date, the plan does not) and emits once.
    orch_deps.get_product_ordering_client().orders[world.order_id] = {
        **orch_deps.get_product_ordering_client().orders[world.order_id],
        "expectedCompletionDate": "2027-02-20T00:00:00Z",
    }
    orch.published_envelopes().clear()
    sweeper.handler({}, None)
    repaired_events = list(orch.published_envelopes())
    orch.published_envelopes().clear()
    assert _event_names(repaired_events)["PlanItemDateChangeEvent"] == 2
    for row in _rows(orch_conn, "orchestration_plan_item"):
        if str(row["plan_id"]) == world.plan_id:
            assert row["committed_date"] == COMMITTED
            assert row["sla_basis_date"] == COMMITTED
            assert row["sla_basis_source"] == "committed"

    # --- PM evaluator backfills from created_at and the current default. ---
    evaluator.handler({}, None)
    pm_events = list(pm.published_envelopes())
    pm.published_envelopes().clear()
    assert pm_order["acceptance_date"] == ACCEPTED
    assert pm_order["lead_time_days"] == 14
    deps_snapshot = pm_order["product_dependencies"]
    if isinstance(deps_snapshot, str):
        deps_snapshot = json.loads(deps_snapshot)
    assert deps_snapshot == []
    milestone = _milestone_row(pm_conn, world.milestone_id)  # type: ignore[arg-type]
    assert milestone["requested_date"] == REQUESTED
    assert milestone["computed_forecast_date"] == FALLBACK_BASIS
    assert milestone["sla_basis_date"] == FALLBACK_BASIS
    assert milestone["sla_basis_source"] == "leadTimeFallback"
    assert milestone["derived_status"] == "onTrack"
    site = _site_row(pm_conn, world.site_id)  # type: ignore[arg-type]
    assert site["site_lead_time_days"] == 14
    assert site["sla_basis_date"] == FALLBACK_BASIS
    assert site["derived_status"] == "onTrack"
    assert _event_names(pm_events)["MilestoneStateChangeEvent"] == 1
    assert _event_names(pm_events)["SiteStateChangeEvent"] == 1
