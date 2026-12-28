"""End-to-end local flow: add-four-date-model (task 6.3).

One continuous story across the three components, driven in-process over the
contract WSGI harnesses and the services' in-memory DSQL fakes, with a fixed
UTC clock and the shared scheduling-defaults provider:

1. order operations sets ``expectedCompletionDate`` 2027-02-21 → exactly one
   ``ProductOrderAttributeValueChangeEvent`` (subject, ``orderid``,
   ``correlationid``);
2. the orchestration coordinator consumes it → committed date and ``committed``
   SLA basis on the plan items; the forecast past the basis raises exactly one
   ``PlanItemAtRiskRaisedEvent`` (for product A) and the project-management
   milestone becomes ``atRisk``;
3. a late completion of product A at 2027-02-21T00:00:00Z recomputes the
   downstream product B forecast to 2027-03-07 in both services and emits the
   site/milestone transition events;
4. the PM override turns the milestone ``onTrack`` (and a duplicate submission
   is idempotent);
5. passing the basis date (2027-02-22) derives ``overdue`` on the single-item
   reads immediately, and one PM evaluator / orchestration sweeper pass
   persists the transition and announces it once;
6. the completion at 2027-02-22T00:00:00Z records the actual dates and derives
   ``complete`` on the site service, site and milestone;
7. denied, malformed, no-date and replayed requests publish nothing.

Run (from the repository root)::

    uv run pytest tests/integration/test_four_date_model_end_to_end_local.py -q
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

ACCEPTANCE = "2027-02-11T00:00:00+00:00"
ACCEPTED = datetime(2027, 2, 11, tzinfo=UTC)
REQUESTED = datetime(2027, 3, 31, tzinfo=UTC)
ITEM_FALLBACK_BASIS = datetime(2027, 2, 25, tzinfo=UTC)
SITE_FALLBACK_BASIS = datetime(2027, 3, 11, tzinfo=UTC)
FORECAST_A = datetime(2027, 2, 25, tzinfo=UTC)
FORECAST_B = datetime(2027, 3, 11, tzinfo=UTC)
COMMITTED = datetime(2027, 2, 21, tzinfo=UTC)
DOWNSTREAM_FORECAST = datetime(2027, 3, 7, tzinfo=UTC)
OVERRIDE_DATE = datetime(2027, 2, 5, tzinfo=UTC)
BOUNDARY = datetime(2027, 2, 22, tzinfo=UTC)
ACTUAL_A = datetime(2027, 2, 21, tzinfo=UTC)
ACTUAL_B = datetime(2027, 2, 22, tzinfo=UTC)

SITE_STATE_CHANGE = "galaxy.project-management.SiteStateChangeEvent"
MILESTONE_STATE_CHANGE = "galaxy.project-management.MilestoneStateChangeEvent"
PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE = (
    "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
)
PRODUCT_ORDER_STATE_CHANGE = "galaxy.product-ordering.ProductOrderStateChangeEvent"
PLAN_ITEM_DATE_CHANGE = "galaxy.orchestration.PlanItemDateChangeEvent"
PLAN_ITEM_STATE_CHANGE = "galaxy.orchestration.PlanItemStateChangeEvent"
PLAN_ITEM_AT_RISK_RAISED = "galaxy.orchestration.PlanItemAtRiskRaisedEvent"
PLAN_ITEM_AT_RISK_CLEARED = "galaxy.orchestration.PlanItemAtRiskClearedEvent"
PLAN_JEOPARDY_RAISED = "galaxy.orchestration.PlanJeopardyRaisedEvent"
PLAN_JEOPARDY_CLEARED = "galaxy.orchestration.PlanJeopardyClearedEvent"
PLAN_STATE_CHANGE = "galaxy.orchestration.OrchestrationPlanStateChangeEvent"

TMF_ERROR_KEYS = {"code", "reason", "message", "status", "referenceError", "@type"}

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
    def get(self) -> SchedulingDefaults:
        return parse_scheduling_defaults(
            json.dumps({"defaultLeadTimeDays": 14, "atRiskWindowDays": 0})
        )


@pytest.fixture(autouse=True)
def scheduling_defaults() -> Iterator[_Defaults]:
    set_scheduling_defaults_reader(_Defaults())
    yield
    reset_scheduling_defaults_reader()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fixed = _Clock(datetime(2027, 2, 12, tzinfo=UTC))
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
# Helpers
# ===========================================================================


def _seed_product_order() -> str:
    order_id = str(uuid.uuid4())
    conn = po.dsql()
    payload = {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": "po-e2e-four-date",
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
                "external_id": "po-e2e-four-date",
                "state": "inProgress",
                "category": "enterprise",
                "description": "E2E four-date order",
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": "2027-03-31T00:00:00+00:00",
                "expected_completion_date": None,
                "order_payload": payload,
                "agreement_reference_id": None,
                "agreement_reference_href": None,
                "intake_path": None,
                "contracted_value_validation": None,
                "created_at": ACCEPTANCE,
                "updated_at": ACCEPTANCE,
            }
        ],
    )
    item_uuid_by_product: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    for product in ("A", "B"):
        uuid_ = str(uuid.uuid4())
        item_uuid_by_product[product] = uuid_
        rows.append(
            {
                "id": uuid_,
                "order_id": order_id,
                "item_key": product,
                "action": "add",
                "quantity": 1,
                "product_specification_id": "spec-e2e",
                "product_specification_version": "1",
                "item_payload": {"product": {"@type": "Product"}},
                "installed_base_entry_id": None,
                "installed_base_inventory_type": None,
                "installed_base_source_system": None,
                "installed_base_read_at": None,
                "created_at": ACCEPTANCE,
            }
        )
    conn.seed("product_order_item", rows)
    conn.seed(
        "product_order_item_relationship",
        [
            {
                "id": str(uuid.uuid4()),
                "order_id": order_id,
                "item_id": item_uuid_by_product["B"],
                "related_item_id": item_uuid_by_product["A"],
                "relationship_type": "reliesOn",
                "created_at": ACCEPTANCE,
            }
        ],
    )
    return order_id


@dataclass
class World:
    order_id: str
    service_order_id: str
    plan_id: str
    item_a: str
    item_b: str
    project_id: str
    milestone_id: str
    site_id: str
    service_a: str
    service_b: str
    order_resource: dict[str, Any] = field(default_factory=dict)


def _fetch_order(order_id: str) -> dict[str, Any]:
    with po.caller_injection():
        result = po.call("GET", f"{PO_BASE}/productOrder/{order_id}")
    assert result.status == 200, result.body
    resource: dict[str, Any] = result.body
    return resource


def _setup_world(clock: _Clock) -> World:
    order_id = _seed_product_order()
    service_order_id = str(uuid.uuid4())
    order_resource = _fetch_order(order_id)

    spec_id = orch.SPEC_ID
    pattern_id = orch.PATTERN_ID
    steps = [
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
    items = []
    for product in ("A", "B"):
        item = orch.service_order_item(
            item_id=f"soi-{product}", spec_id=spec_id, sites=["site-a"]
        )
        item["productOrderItemId"] = product
        items.append(item)
    orch.upstream().orders[service_order_id] = orch.service_order(
        service_order_id=service_order_id,
        product_order_id=order_id,
        items=items,
        requested_completion_date="2027-03-31T00:00:00+00:00",
    )
    orch.catalog().spec_refs[spec_id] = pattern_id
    orch.catalog().patterns[pattern_id] = orch.resolved_pattern(
        version=1, steps=steps
    )
    orch_deps.get_product_ordering_client().orders[order_id] = order_resource
    pm.order_client().orders[order_id] = order_resource
    pm.party_client().resolved["c-1"] = ("c-1", "Acme Corp")

    result = plan_builder.build_plan_for_service_order(
        service_order_id,
        correlation_id="corr-e2e-build",
        now=clock.now,
    )
    assert result.created is True
    plan_id = str(result.plan["id"])
    items_by_product: dict[str, str] = {}
    for row in orch.dsql().tables.get("orchestration_plan_item", []):
        if str(row["plan_id"]) == plan_id:
            items_by_product[str(row["product_order_item_id"])] = str(row["id"])

    with use_correlation("corr-e2e-ensure"):
        projection.ensure_project(order_id)
    pm_conn = pm.dsql()
    order_row = next(
        row
        for row in pm_conn.tables.get("project_order", [])
        if str(row.get("order_id")) == order_id
    )
    order_row_id = str(order_row["id"])
    milestone = next(
        row
        for row in pm_conn.tables.get("project_milestone", [])
        if str(row.get("order_project_id")) == order_row_id
    )
    site_link = next(
        row
        for row in pm_conn.tables.get("project_order_site", [])
        if str(row.get("order_project_id")) == order_row_id
    )
    services = {
        str(row["order_item_id"]): str(row["id"])
        for row in pm_conn.tables.get("project_order_item", [])
        if str(row.get("order_project_id")) == order_row_id
    }

    po.published_envelopes().clear()
    orch.published_envelopes().clear()
    pm.published_envelopes().clear()
    return World(
        order_id=order_id,
        service_order_id=service_order_id,
        plan_id=plan_id,
        item_a=items_by_product["A"],
        item_b=items_by_product["B"],
        project_id=str(order_row["customer_project_id"]),
        milestone_id=str(milestone["id"]),
        site_id=str(site_link["site_id"]),
        service_a=services["A"],
        service_b=services["B"],
        order_resource=order_resource,
    )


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
    correlation_id: str = "corr-e2e",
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


def _orch_item(world: World, product: str) -> dict[str, Any]:
    item_id = world.item_a if product == "A" else world.item_b
    return next(
        row
        for row in _rows(orch.dsql(), "orchestration_plan_item")
        if str(row["plan_id"]) == world.plan_id and str(row["id"]) == item_id
    )


def _pm_order(world: World) -> dict[str, Any]:
    return next(
        row
        for row in _rows(pm.dsql(), "project_order")
        if str(row["order_id"]) == world.order_id
    )


def _pm_item(world: World, service_id: str) -> dict[str, Any]:
    return next(
        row
        for row in _rows(pm.dsql(), "project_order_item")
        if str(row["id"]) == service_id
    )


def _pm_site(world: World) -> dict[str, Any]:
    return next(
        row for row in _rows(pm.dsql(), "project_site") if str(row["id"]) == world.site_id
    )


def _pm_milestone(world: World) -> dict[str, Any]:
    return next(
        row
        for row in _rows(pm.dsql(), "project_milestone")
        if str(row["id"]) == world.milestone_id
    )


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, (result.status, result.body)
    assert isinstance(result.body, dict)
    assert set(result.body) <= TMF_ERROR_KEYS, result.body
    assert result.body.get("code") == str(status)
    assert result.body.get("reason")


# ===========================================================================
# The end-to-end story
# ===========================================================================


def test_four_date_model_end_to_end_local_flow(clock: _Clock) -> None:
    # --- Build at 2027-02-12: fallback basis + initial derived statuses. ---
    clock.set(datetime(2027, 2, 12, tzinfo=UTC))
    world = _setup_world(clock)
    a = _orch_item(world, "A")
    b = _orch_item(world, "B")
    assert a["forecast_date"] == FORECAST_A
    assert a["sla_basis_date"] == ITEM_FALLBACK_BASIS
    assert a["sla_basis_source"] == "leadTimeFallback"
    assert a["derived_status"] == "onTrack"
    assert a["at_risk"] is False
    assert b["forecast_date"] == FORECAST_B
    assert b["sla_basis_date"] == ITEM_FALLBACK_BASIS
    assert b["derived_status"] == "atRisk"
    assert b["at_risk"] is True
    milestone = _pm_milestone(world)
    assert milestone["computed_forecast_date"] == SITE_FALLBACK_BASIS
    assert milestone["sla_basis_date"] == SITE_FALLBACK_BASIS
    assert milestone["sla_basis_source"] == "leadTimeFallback"
    assert milestone["derived_status"] == "onTrack"
    assert milestone["committed_date"] is None

    # --- 1. order operations sets the committed date (with replay). ---
    clock.set(datetime(2027, 2, 19, tzinfo=UTC))
    patch_headers = {
        "Content-Type": "application/merge-patch+json",
        "Idempotency-Key": "e2e-patch-1",
        "X-Correlation-Id": "corr-e2e-foc",
    }
    with po.caller_injection(), po.idempotency_table_env():
        po.set_caller(po.ORDER_OPERATIONS_CALLER)
        result = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{world.order_id}",
            headers=patch_headers,
            json_body={"expectedCompletionDate": "2027-02-21T00:00:00Z"},
        )
        assert result.status == 200, result.body
        assert result.body["expectedCompletionDate"] == "2027-02-21T00:00:00+00:00"
        assert result.body["requestedCompletionDate"] == "2027-03-31T00:00:00+00:00"
        po_envelopes = list(po.published_envelopes())
        po.published_envelopes().clear()
        assert len(po_envelopes) == 1
        event = po_envelopes[0]
        assert event["type"] == PRODUCT_ORDER_ATTRIBUTE_VALUE_CHANGE
        assert event["source"] == "urn:galaxy:product-ordering"
        assert event["subject"] == world.order_id
        assert event["orderid"] == world.order_id
        assert event["correlationid"] == "corr-e2e-foc"
        assert event["data"]["event"]["productOrder"]["id"] == world.order_id
        assert (
            event["data"]["event"]["productOrder"]["expectedCompletionDate"]
            == "2027-02-21T00:00:00+00:00"
        )
        assert event["data"]["event"]["productOrder"]["changedFields"] == [
            "expectedCompletionDate"
        ]

        # Replay under the same Idempotency-Key: original result, no event.
        replay = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{world.order_id}",
            headers=patch_headers,
            json_body={"expectedCompletionDate": "2027-02-21T00:00:00Z"},
        )
        assert replay.status == 200, replay.body
        assert replay.body["expectedCompletionDate"] == "2027-02-21T00:00:00+00:00"
        assert po.published_envelopes() == []

    # Sync the read-back fakes with the updated order.
    updated_order = _fetch_order(world.order_id)
    world.order_resource = updated_order
    orch_deps.get_product_ordering_client().orders[world.order_id] = updated_order
    pm.order_client().orders[world.order_id] = updated_order

    # --- 2. committed date flows to the plan items and the milestone. ---
    orch_envelopes = _deliver_coordinator(po_envelopes, "orchestration-po")
    orch_counts = _event_names(orch_envelopes)
    assert orch_counts["PlanItemDateChangeEvent"] == 2
    assert orch_counts["PlanItemAtRiskRaisedEvent"] == 1
    assert orch_counts["PlanJeopardyRaisedEvent"] == 2
    assert set(orch_counts) == {
        "PlanItemDateChangeEvent",
        "PlanItemAtRiskRaisedEvent",
        "PlanJeopardyRaisedEvent",
    }
    for env in orch_envelopes:
        assert env["orderid"] == world.order_id
        assert env["correlationid"] == "corr-e2e-foc"
    date_changes = [
        env for env in orch_envelopes if env["type"] == PLAN_ITEM_DATE_CHANGE
    ]
    assert {env["subject"] for env in date_changes} == {world.item_a, world.item_b}
    for env in date_changes:
        payload = env["data"]["event"]["planItem"]
        assert payload["committedDate"] == "2027-02-21T00:00:00+00:00"
        assert payload["slaBasisDate"] == "2027-02-21T00:00:00+00:00"
        assert payload["slaBasisSource"] == "committed"
        assert payload["requestedDate"] == "2027-03-31T00:00:00+00:00"
    raised = [
        env for env in orch_envelopes if env["type"] == PLAN_ITEM_AT_RISK_RAISED
    ]
    assert len(raised) == 1
    assert raised[0]["subject"] == world.item_a
    assert raised[0]["data"]["event"]["planItem"]["atRisk"] is True
    assert raised[0]["data"]["event"]["planItem"]["reason"] == "forecast-past-basis"
    assert raised[0]["data"]["event"]["planItem"]["slaBasisDate"] == (
        "2027-02-21T00:00:00+00:00"
    )

    assert _orch_item(world, "A")["committed_date"] == COMMITTED
    assert _orch_item(world, "A")["sla_basis_source"] == "committed"
    assert _orch_item(world, "A")["at_risk"] is True
    assert _orch_item(world, "A")["derived_status"] == "atRisk"
    assert _orch_item(world, "B")["committed_date"] == COMMITTED
    assert _orch_item(world, "B")["sla_basis_source"] == "committed"
    assert _orch_item(world, "B")["derived_status"] == "atRisk"

    # Project management consumer: the attribute-change event moves the
    # milestone and site to the committed basis and At-Risk.
    pm_from_order = _deliver_consumer(po_envelopes, "project-management")
    pm_counts = _event_names(pm_from_order)
    assert pm_counts["MilestoneStateChangeEvent"] == 1
    assert pm_counts["SiteStateChangeEvent"] == 1
    assert set(pm_counts) == {"MilestoneStateChangeEvent", "SiteStateChangeEvent"}
    assert {env["subject"] for env in pm_from_order} == {
        world.milestone_id,
        world.site_id,
    }
    for env in pm_from_order:
        assert env["orderid"] == world.order_id
        assert env["correlationid"] == "corr-e2e-foc"
    milestone_events = [
        env for env in pm_from_order if env["type"] == MILESTONE_STATE_CHANGE
    ]
    assert milestone_events[0]["subject"] == world.milestone_id
    assert milestone_events[0]["data"]["event"]["milestone"]["committedDate"] == (
        "2027-02-21T00:00:00+00:00"
    )
    assert milestone_events[0]["data"]["event"]["milestone"]["derivedStatus"] == (
        "atRisk"
    )

    # The date-change events are already reflected by the order refresh (no
    # further transition); the at-risk / jeopardy events roll their jeopardy
    # into the milestone once (the one MilestoneStateChangeEvent below).
    other_orch = [
        env for env in orch_envelopes if env["type"] != PLAN_ITEM_DATE_CHANGE
    ]
    assert _deliver_consumer(date_changes, "project-management-orch") == []
    pm_jeopardy = _deliver_consumer(other_orch, "project-management-orch")
    assert _event_names(pm_jeopardy)["MilestoneStateChangeEvent"] == 1
    assert _pm_milestone(world)["jeopardy"] is True
    assert any(env["type"] == PLAN_ITEM_AT_RISK_RAISED for env in raised)

    milestone = _pm_milestone(world)
    assert milestone["committed_date"] == COMMITTED
    assert milestone["sla_basis_date"] == COMMITTED
    assert milestone["sla_basis_source"] == "committed"
    assert milestone["computed_forecast_date"] == FORECAST_B
    assert milestone["derived_status"] == "atRisk"
    site = _pm_site(world)
    assert site["committed_date"] == COMMITTED
    assert site["sla_basis_date"] == COMMITTED
    assert site["derived_status"] == "atRisk"
    assert _pm_item(world, world.service_a)["committed_date"] == COMMITTED
    assert _pm_item(world, world.service_b)["committed_date"] == COMMITTED
    assert _pm_item(world, world.service_a)["derived_status"] == "atRisk"
    assert _pm_item(world, world.service_b)["derived_status"] == "atRisk"

    # --- 3. late completion of A at 2027-02-21T00:00:00Z. ---
    clock.set(ACTUAL_A)
    a_row = _orch_item(world, "A")
    a_row["state"] = "completed"
    a_row["actual_date"] = ACTUAL_A
    a_row["forecast_date"] = ACTUAL_A
    a_row["derived_status"] = "complete"
    a_row["at_risk"] = False
    a_row["overdue"] = False
    a_row["step_timer_jeopardy"] = False
    a_row["slippage_jeopardy"] = False
    a_row["hold_jeopardy"] = False
    a_row["fallout_jeopardy"] = False
    a_row["jeopardy"] = False
    a_row["jeopardy_reason"] = None
    complete_a = _envelope(
        "orchestration",
        PLAN_ITEM_STATE_CHANGE,
        subject=world.item_a,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": world.item_a,
                "planId": world.plan_id,
                "state": "completed",
            }
        },
        correlation_id="corr-e2e-complete-a",
    )
    orch_complete = _deliver_coordinator([complete_a], "orchestration-self")
    orch_counts = _event_names(orch_complete)
    assert orch_counts["PlanItemDateChangeEvent"] == 1
    assert set(orch_counts) == {"PlanItemDateChangeEvent"}
    b_date_change = [
        env
        for env in orch_complete
        if env["type"] == PLAN_ITEM_DATE_CHANGE and env["subject"] == world.item_b
    ]
    assert len(b_date_change) == 1
    assert (
        b_date_change[0]["data"]["event"]["planItem"]["forecastDate"]
        == "2027-03-07T00:00:00+00:00"
    )
    assert b_date_change[0]["orderid"] == world.order_id
    assert b_date_change[0]["correlationid"] == "corr-e2e-complete-a"
    # The ready item B is started (pending → running) with its state-change
    # event committed in the same transaction.
    start_rows = [
        row
        for row in _rows(orch.dsql(), "orchestration_outbox")
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
        and row["payload"]["subject"] == world.item_b
        and row["payload"]["correlationid"] == "corr-e2e-complete-a"
    ]
    assert len(start_rows) == 1
    assert start_rows[0]["payload"]["data"]["event"]["planItem"]["state"] == "running"
    assert _orch_item(world, "A")["actual_date"] == ACTUAL_A
    assert _orch_item(world, "A")["forecast_date"] == ACTUAL_A
    assert _orch_item(world, "B")["forecast_date"] == DOWNSTREAM_FORECAST

    # PM: the PlanItemDateChangeEvent carrying A's actual date.
    a_date_change = _envelope(
        "orchestration",
        PLAN_ITEM_DATE_CHANGE,
        subject=world.item_a,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": world.item_a,
                "planId": world.plan_id,
                "productOrderItemId": "A",
                "forecastDate": "2027-02-21T00:00:00+00:00",
                "actualDate": "2027-02-21T00:00:00+00:00",
                "slaBasisDate": "2027-02-21T00:00:00+00:00",
                "slaBasisSource": "committed",
                "derivedStatus": "complete",
            }
        },
        correlation_id="corr-e2e-complete-a",
    )
    pm_completion = _deliver_consumer([a_date_change], "project-management-orch")
    pm_counts = _event_names(pm_completion)
    assert pm_counts["MilestoneStateChangeEvent"] == 1
    assert pm_counts["SiteStateChangeEvent"] == 1
    assert set(pm_counts) == {"MilestoneStateChangeEvent", "SiteStateChangeEvent"}
    assert {env["subject"] for env in pm_completion} == {
        world.milestone_id,
        world.site_id,
    }
    assert _deliver_consumer(b_date_change, "project-management-orch") == []
    assert _pm_item(world, world.service_a)["actual_date"] == ACTUAL_A
    assert _pm_item(world, world.service_a)["derived_status"] == "complete"
    assert _pm_item(world, world.service_b)["computed_forecast_date"] == (
        DOWNSTREAM_FORECAST
    )
    assert _pm_item(world, world.service_b)["derived_status"] == "atRisk"
    assert _pm_milestone(world)["computed_forecast_date"] == DOWNSTREAM_FORECAST
    assert _pm_milestone(world)["derived_status"] == "atRisk"
    assert _pm_site(world)["computed_forecast_date"] == DOWNSTREAM_FORECAST
    assert _pm_site(world)["derived_status"] == "atRisk"

    # --- 4. PM override turns the milestone On-Track. ---
    with pm.caller_injection(), pm.idempotency_table_env():
        pm.set_caller(pm.PM_CALLER)
        # Rejected override: missing reason → 400, nothing stored, no event.
        rejected = pm.call(
            "PUT",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers={
                "Idempotency-Key": "e2e-override-bad",
                "X-Correlation-Id": "corr-e2e-bad",
            },
            json_body={"forecastDate": "2027-02-05T00:00:00Z"},
        )
        _assert_tmf_error(rejected, 400)
        assert pm.published_envelopes() == []
        assert _pm_milestone(world).get("forecast_override_date") is None

        # Rejected override: bare date forecastDate → 400, nothing stored.
        rejected_date = pm.call(
            "PUT",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers={
                "Idempotency-Key": "e2e-override-baddate",
                "X-Correlation-Id": "corr-e2e-baddate",
            },
            json_body={
                "forecastDate": "2027-02-05",
                "reason": "vendor confirmed earlier delivery",
            },
        )
        _assert_tmf_error(rejected_date, 400)
        assert pm.published_envelopes() == []
        assert _pm_milestone(world).get("forecast_override_date") is None

        reason = "vendor confirmed earlier delivery"
        override_headers = {
            "Idempotency-Key": "e2e-override-1",
            "X-Correlation-Id": "corr-e2e-override",
        }
        override_body = {
            "forecastDate": "2027-02-05T00:00:00Z",
            "reason": reason,
        }
        overridden = pm.call(
            "PUT",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers=override_headers,
            json_body=override_body,
        )
        assert overridden.status == 200, overridden.body
        assert overridden.body["forecastOverridden"] is True
        assert overridden.body["forecastDate"] == "2027-02-05T00:00:00+00:00"
        assert overridden.body["computedForecastDate"] == "2027-03-07T00:00:00+00:00"
        assert overridden.body["derivedStatus"] == "onTrack"
        assert overridden.body["forecastOverride"]["actor"] == pm.PM_CALLER.subject
        override_events = list(pm.published_envelopes())
        pm.published_envelopes().clear()
        assert len(override_events) == 1
        assert override_events[0]["type"] == MILESTONE_STATE_CHANGE
        assert override_events[0]["subject"] == world.milestone_id
        assert override_events[0]["orderid"] == world.order_id
        assert override_events[0]["correlationid"] == "corr-e2e-override"
        assert override_events[0]["data"]["event"]["milestone"]["forecastOverridden"] is True
        assert override_events[0]["data"]["event"]["milestone"]["forecastDate"] == (
            "2027-02-05T00:00:00+00:00"
        )
        assert reason not in json.dumps(override_events[0])

        # Duplicate override submission is idempotent (one override, one event).
        audit_count = len(_rows(pm.dsql(), "project_audit_record"))
        replay = pm.call(
            "PUT",
            f"{PM_BASE}/milestone/{world.milestone_id}/forecastOverride",
            headers=override_headers,
            json_body=override_body,
        )
        assert replay.status == 200, replay.body
        assert replay.body["forecastDate"] == "2027-02-05T00:00:00+00:00"
        assert pm.published_envelopes() == []
        assert len(_rows(pm.dsql(), "project_audit_record")) == audit_count
        milestone = _pm_milestone(world)
        assert milestone["forecast_override_date"] == OVERRIDE_DATE
        assert milestone["derived_status"] == "onTrack"
        assert milestone["forecast_override_actor"] == pm.PM_CALLER.subject

    # --- 5. passing the basis date derives overdue. ---
    clock.set(BOUNDARY)
    with pm.caller_injection():
        pm.set_caller(pm.ADMIN_CALLER)
        milestone_read = pm.call("GET", f"{PM_BASE}/milestone/{world.milestone_id}")
    assert milestone_read.status == 200, milestone_read.body
    assert milestone_read.body["derivedStatus"] == "overdue"
    assert milestone_read.body["slaBasisDate"] == "2027-02-21T00:00:00+00:00"
    assert milestone_read.body["slaBasisSource"] == "committed"
    assert milestone_read.body["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert _pm_milestone(world)["derived_status"] == "onTrack"

    with orch.caller_injection():
        job_read = orch.call("GET", f"{ORCH_BASE}/job/{world.item_b}")
    assert job_read.status == 200, job_read.body
    assert job_read.body["derivedStatus"] == "overdue"
    assert job_read.body["overdue"] is True
    assert job_read.body["atRisk"] is False
    assert job_read.body["jeopardy"] is False
    assert job_read.body["slaBasisDate"] == "2027-02-21T00:00:00+00:00"
    assert job_read.body["slaBasisSource"] == "committed"
    assert job_read.body["actualDate"] is None
    assert _orch_item(world, "B")["derived_status"] == "atRisk"

    # One PM evaluator pass persists the overdue status and announces once.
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
    } == {world.milestone_id}
    assert {
        env["subject"]
        for env in pm_events
        if env["type"] == SITE_STATE_CHANGE
    } == {world.site_id}
    assert _pm_milestone(world)["derived_status"] == "overdue"
    assert _pm_site(world)["derived_status"] == "overdue"

    # One orchestration sweeper pass persists the overdue and clears the
    # At-Risk and slippage jeopardy once.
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
    } == {world.item_b}
    assert {
        env["subject"]
        for env in orch_events
        if env["type"] == PLAN_JEOPARDY_CLEARED
    } == {world.item_b}
    b_row = _orch_item(world, "B")
    assert b_row["derived_status"] == "overdue"
    assert b_row["overdue"] is True
    assert b_row["at_risk"] is False
    assert b_row["jeopardy"] is False

    # --- 6. completion records the actual date and derives complete. ---
    clock.set(ACTUAL_B)
    b_row["state"] = "completed"
    b_row["actual_date"] = ACTUAL_B
    b_row["forecast_date"] = ACTUAL_B
    b_row["derived_status"] = "complete"
    b_row["at_risk"] = False
    b_row["overdue"] = False
    b_row["step_timer_jeopardy"] = False
    b_row["slippage_jeopardy"] = False
    b_row["hold_jeopardy"] = False
    b_row["fallout_jeopardy"] = False
    b_row["jeopardy"] = False
    b_row["jeopardy_reason"] = None
    complete_b = _envelope(
        "orchestration",
        PLAN_ITEM_STATE_CHANGE,
        subject=world.item_b,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": world.item_b,
                "planId": world.plan_id,
                "state": "completed",
            }
        },
        correlation_id="corr-e2e-complete-b",
    )
    _deliver_coordinator([complete_b], "orchestration-self")
    assert _orch_item(world, "B")["actual_date"] == ACTUAL_B
    assert _orch_item(world, "B")["forecast_date"] == ACTUAL_B
    assert _orch_item(world, "B")["derived_status"] == "complete"
    assert _orch_item(world, "A")["derived_status"] == "complete"
    plan_row = next(
        row
        for row in _rows(orch.dsql(), "orchestration_plan")
        if str(row["id"]) == world.plan_id
    )
    assert plan_row["state"] == "completed"
    plan_events = [
        row
        for row in _rows(orch.dsql(), "orchestration_outbox")
        if row["payload"]["type"] == PLAN_STATE_CHANGE
        and row["payload"]["subject"] == world.plan_id
        and row["payload"]["correlationid"] == "corr-e2e-complete-b"
    ]
    assert len(plan_events) == 1
    assert plan_events[0]["payload"]["data"]["event"]["orchestrationPlan"]["state"] == (
        "completed"
    )

    # PM: the executor's date-change event with B's actual date, then the
    # order-completed state event marks the milestone achieved.
    b_date_change = _envelope(
        "orchestration",
        PLAN_ITEM_DATE_CHANGE,
        subject=world.item_b,
        order_id=world.order_id,
        event={
            "planItem": {
                "id": world.item_b,
                "planId": world.plan_id,
                "productOrderItemId": "B",
                "actualDate": "2027-02-22T00:00:00+00:00",
                "derivedStatus": "complete",
            }
        },
        correlation_id="corr-e2e-complete-b",
    )
    pm_after_b = _deliver_consumer([b_date_change], "project-management-orch")
    assert _pm_item(world, world.service_b)["actual_date"] == ACTUAL_B
    assert _pm_item(world, world.service_b)["derived_status"] == "complete"
    assert _pm_site(world)["actual_date"] == ACTUAL_B
    assert _pm_site(world)["derived_status"] == "complete"
    assert _event_names(pm_after_b)["SiteStateChangeEvent"] == 1

    completed_order = {**world.order_resource, "state": "completed"}
    pm.order_client().orders[world.order_id] = completed_order
    order_completed = _envelope(
        "product-ordering",
        PRODUCT_ORDER_STATE_CHANGE,
        subject=world.order_id,
        order_id=world.order_id,
        event={"productOrder": {"id": world.order_id, "state": "completed"}},
        correlation_id="corr-e2e-order-complete",
    )
    pm_after_order = _deliver_consumer([order_completed], "project-management")
    assert _event_names(pm_after_order)["MilestoneStateChangeEvent"] == 1
    milestone = _pm_milestone(world)
    assert milestone["state"] == "achieved"
    assert milestone["actual_date"] == ACTUAL_B
    assert milestone["derived_status"] == "complete"
    assert _pm_item(world, world.service_a)["actual_date"] == ACTUAL_A
    assert _pm_item(world, world.service_a)["derived_status"] == "complete"
    assert _pm_item(world, world.service_b)["actual_date"] == ACTUAL_B
    assert _pm_item(world, world.service_b)["derived_status"] == "complete"
    assert _pm_site(world)["actual_date"] == ACTUAL_B
    assert _pm_site(world)["derived_status"] == "complete"

    with pm.caller_injection():
        pm.set_caller(pm.ADMIN_CALLER)
        final_milestone = pm.call(
            "GET", f"{PM_BASE}/milestone/{world.milestone_id}"
        )
    assert final_milestone.status == 200, final_milestone.body
    assert final_milestone.body["actualDate"] == "2027-02-22T00:00:00+00:00"
    assert final_milestone.body["derivedStatus"] == "complete"
    assert final_milestone.body["state"] == "achieved"

    # --- 7. denied, malformed and no-date requests publish nothing. ---
    with po.caller_injection(), po.idempotency_table_env():
        po.set_caller(po.ORDER_OPERATIONS_CALLER)
        po.set_policy(decision="ALLOW")
        po.published_envelopes().clear()
        # No-date patch (description only): 200, no event.
        description_only = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{world.order_id}",
            headers={
                "Content-Type": "application/merge-patch+json",
                "X-Correlation-Id": "corr-e2e-desc",
            },
            json_body={"description": "still in progress"},
        )
        assert description_only.status == 200, description_only.body
        assert description_only.body["description"] == "still in progress"
        assert po.published_envelopes() == []

        # Malformed date: 400 TMF Error, no event, unchanged.
        malformed = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{world.order_id}",
            headers={
                "Content-Type": "application/merge-patch+json",
                "X-Correlation-Id": "corr-e2e-bad",
            },
            json_body={"expectedCompletionDate": "next week"},
        )
        _assert_tmf_error(malformed, 400)
        assert po.published_envelopes() == []
        current = _fetch_order(world.order_id)
        assert current["expectedCompletionDate"] == "2027-02-21T00:00:00+00:00"

        # Denied caller: 403 TMF Error with no data, no event, unchanged.
        po.set_caller(po.PM_CALLER)
        po.set_policy(decision="EXPLICIT_DENY")
        denied = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{world.order_id}",
            headers={
                "Content-Type": "application/merge-patch+json",
                "X-Correlation-Id": "corr-e2e-denied",
            },
            json_body={"expectedCompletionDate": "2027-03-01T00:00:00Z"},
        )
        _assert_tmf_error(denied, 403)
        assert po.published_envelopes() == []
        assert _fetch_order(world.order_id)["expectedCompletionDate"] == (
            "2027-02-21T00:00:00+00:00"
        )
        po.set_policy(decision="ALLOW")
        po.set_caller(po.ORDER_OPERATIONS_CALLER)
