"""Contract tests for ``bind-plan-items-to-their-site`` (task 4.1).

Covers the contract-level scenarios of the orchestration spec delta and the
delivery of the recorded site across the contract surfaces:

- R3.1 ``GET /job/{id}`` and the embedded ``job[]`` of ``GET /processFlow/{id}``
  report the stored ``siteId``;
- R3.2 ``GET /job?siteId=site-a`` and ``GET /processFlow/{id}/job?siteId=site-a``
  return ``X-Total-Count`` 4 / ``X-Result-Count`` 4 for the 12-item three-site
  plan, exactly the four steps of ``site-a``; a stored-without-site plan
  filtered by ``siteId`` matches 0;
- R3.3 an item stored without a site reports no ``siteId`` attribute;
- R3.4 the four site-declaring plan-item events
  (``PlanItemStateChangeEvent``, ``PlanItemDateChangeEvent``,
  ``PlanItemAtRiskRaisedEvent``, ``PlanItemAtRiskClearedEvent``) carry
  ``siteId`` ``site-a``, subject the item id and the extensions
  ``orderid``/``correlationid``;
- R3.5 an item without a site publishes ``PlanItemStateChangeEvent`` ``completed``
  with no ``siteId``;
- R3.6 the manual-task read reports ``siteId`` when the item recorded one and
  reports no attribute when the item has none (this assertion lives here
  because ``tests/contract/test_manual_task_contract.py`` is run read-only);
- R3.7 the mapped work request to ``cosmos`` carries ``siteRef`` ``site-a`` and
  the simulator answers 201 with ``siteRef`` ``site-a``;
- R3.8 a work request with ``siteRef`` absent/null is refused 400 and creates
  no work record;
- R4.3/R4.4 the service-catalog dry-run preview is unchanged: ``siteId`` null
  on every non-fan-out preview item, and one item per site for a fan-out step
  with a three-site sample;
- R5.1 the plan read omits ``processFlowSpecification``;
- R5.2 ``fields=processFlowSpecification`` returns identity attributes and no
  value;
- V-6 the description-only contract edit changed no security scheme, operation,
  parameter, ``required``, type or version (the base-revision comparison runs
  when git is available; the structural invariants are always asserted).

The orchestration harness (``orchestration_wsgi.py``), the service-catalog
harness (``service_catalog_wsgi.py``) and the fulfillment simulator harness
(``fulfillment_simulator_wsgi.py``) drive the real handler code with in-memory
fakes and a moto-backed simulator state table — no AWS, no network.

Run (from the repository root)::

    uv run pytest tests/contract/test_plan_item_sites.py -q
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "services" / "integration-hub" / "src"))

# Import order matters: both orchestration_wsgi and service_catalog_wsgi
# install a process-wide ``galaxy_common.handler.authenticate`` fake at import
# (the m-0200 lesson); the tests re-apply the harness they need via the
# context managers below.
import orchestration_wsgi as orch
import service_catalog_wsgi as svc
from fulfillment_simulator_wsgi import (
    SENTINEL_API_KEY,
    create_state_table,
)
from fulfillment_simulator_wsgi import (
    Harness as SimulatorHarness,
)
from galaxy_common.events import build_envelope
from galaxy_common.testing import make_api_event
from orchestration import events

BASE = "/tmf-api/processFlowManagement/v4"
PROCESS_FLOWS = f"{BASE}/processFlow"
JOBS = f"{BASE}/job"
MANUAL_TASKS = f"{BASE}/manualTask"
SC_BASE = "/tmf-api/serviceCatalogManagement/v5"
SC_SPECS = f"{SC_BASE}/serviceSpecification"
SC_PATTERNS = f"{SC_BASE}/fulfillmentPattern"

SITE_STEPS = ("pilot-check", "cosmos-activate", "oso-activate", "service-live")
SITES = ("site-a", "site-b", "site-c")
PLAN_ID = orch.PLAN_ID
ITEM_ID = orch.ITEM_ID
PRODUCT_ORDER_ID = orch.PRODUCT_ORDER_ID
SERVICE_ORDER_ID = orch.SERVICE_ORDER_ID
SERVICE_ORDER_ITEM_ID = orch.SERVICE_ORDER_ITEM_ID
CORRELATION_ID = "corr-contract-sites-1"
SIM_TABLE = "cosmos-simulator-state-plan-sites-contract"
SIM_SPEC = ROOT / "contracts" / "openapi" / "simulators" / "cosmos.yaml"
SC_IDEMPOTENCY_TABLE = "galaxy-idempotency-sc-contract"

# ---------------------------------------------------------------------------
# Simulator harness and moto state table (module scope)
# ---------------------------------------------------------------------------

sim = SimulatorHarness(
    system_id="cosmos",
    src_path=ROOT / "simulators" / "cosmos" / "src",
    spec_path=SIM_SPEC,
    table_name=SIM_TABLE,
)


@pytest.fixture(scope="module", autouse=True)
def _moto_simulator_table() -> Iterator[None]:
    """The simulator state table and the service-catalog idempotency table."""
    import boto3
    from moto import mock_aws

    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = SC_IDEMPOTENCY_TABLE
    try:
        with mock_aws():
            boto3.client("dynamodb", region_name="us-east-2").create_table(
                TableName=SC_IDEMPOTENCY_TABLE,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            create_state_table(
                boto3.resource("dynamodb", region_name="us-east-2"), SIM_TABLE
            )
            yield
    finally:
        if previous is None:
            os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
        else:
            os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> Iterator[None]:
    """Fresh orchestration fakes and simulator run state before every test."""
    orch.reset_harness()
    sim.reset_harness()
    yield


@contextlib.contextmanager
def _sc_caller() -> Iterator[None]:
    """Re-apply the service-catalog caller injection for the block."""
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    svc._inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


def _demo() -> Any:
    """Load ``scripts/demo-walking-skeleton.py`` (the delivered mapping bodies)."""
    name = "demo_walking_skeleton_plan_sites_contract"
    if name in sys.modules:
        return sys.modules[name]
    spec = spec_from_file_location(name, ROOT / "scripts" / "demo-walking-skeleton.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _mapping_expression(system_id: str, suffix: str) -> str:
    for body in _demo()._mapping_bodies(system_id):
        if body["id"] == f"{system_id}-{suffix}":
            return str(body["expression"])
    raise AssertionError(f"no mapping {system_id}-{suffix}")


def _evaluate_mapping(expression: str, data: Any) -> Any:
    """Evaluate a delivered mapping expression on the integration-hub engine."""
    try:
        from integration_hub import mappings
    except ImportError as exc:  # pragma: no cover — requires the hub member
        pytest.skip(
            f"integration-hub mapping engine unavailable in this environment: {exc}"
        )
    return mappings.evaluate_expression(expression, data, timeout_ms=2000)


def _sim_call(
    method: str,
    path: str,
    *,
    body: Any = None,
    key: str | None = None,
) -> tuple[int, Any]:
    """Drive the real cosmos simulator router over the vendor surface."""
    headers = {"X-Api-Key": SENTINEL_API_KEY}
    if key is not None:
        headers["Idempotency-Key"] = key
    event = make_api_event(method=method, path=path, headers=headers, body=body)
    result = sim._handler()(event, None)
    status = int(result["statusCode"])
    payload = json.loads(result["body"]) if result.get("body") else None
    return status, payload


# ---------------------------------------------------------------------------
# Seed helpers (the 12-item three-site plan and the event row)
# ---------------------------------------------------------------------------


def _item_id(site: str, step: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"galaxy:plan-sites:{site}:{step}"))


def _seed_three_site_plan() -> dict[str, str]:
    """Seed the 12-item three-site plan (4 steps per site) under PLAN_ID."""
    conn = orch.dsql()
    conn.tables["orchestration_plan"] = []
    conn.tables["orchestration_plan_item"] = []
    conn.tables["orchestration_outbox"] = []
    conn.seed(
        "orchestration_plan",
        [
            {
                "id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "state": "active",
                "generation": 1,
                "jeopardy": False,
                "hold_reason": None,
                "cancellation_ref": None,
                "last_applied_revision_ref": None,
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )
    by_step: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    for site_index, site in enumerate(SITES):
        for step_index, step in enumerate(SITE_STEPS):
            item_id = _item_id(site, step)
            if site == "site-a":
                by_step[step] = item_id
            rows.append(
                {
                    "id": item_id,
                    "plan_id": PLAN_ID,
                    "service_order_id": SERVICE_ORDER_ID,
                    "product_order_id": PRODUCT_ORDER_ID,
                    "service_order_item_id": f"soi-{site_index}",
                    "pattern_id": orch.PATTERN_ID,
                    "pattern_version": 1,
                    "step_id": step,
                    "step_name": "Service live" if step == "service-live" else None,
                    "site_id": site,
                    "input_fingerprint": "f" * 64,
                    "depends_on": [],
                    "state": "pending",
                    "ponr": step == "service-live",
                    "past_ponr": False,
                    "attempt": 1,
                    "execution_generation": 1,
                    "started_execution_generation": None,
                    "started_attempt": None,
                    "execution_arn": None,
                    "execution_name": None,
                    "callback_id": None,
                    "external_refs": {},
                    "jeopardy": False,
                    "jeopardy_raised_at": None,
                    "due_date": "2026-12-31T00:00:00+00:00",
                    "resume_state": None,
                    "last_error": None,
                    "state_changed_at": "2026-12-11T08:00:00+00:00",
                    "created_at": "2026-12-11T08:00:00+00:00",
                    "updated_at": "2026-12-11T08:00:00+00:00",
                }
            )
    conn.seed("orchestration_plan_item", rows)
    return by_step


def _event_row(
    *, item_id: str = ITEM_ID, site_id: str | None = "site-a", state: str = "running"
) -> dict[str, Any]:
    """One plan-item row for the delivered event builders."""
    return {
        "id": item_id,
        "plan_id": PLAN_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "product_order_item_id": "poi-1",
        "state": state,
        "attempt": 1,
        "execution_generation": 1,
        "step_id": "activate-security",
        "step_name": "Service live",
        "site_id": site_id,
        "requested_date": "2027-03-31T00:00:00+00:00",
        "committed_date": "2027-02-20T00:00:00+00:00",
        "forecast_date": "2027-02-25T00:00:00+00:00",
        "actual_date": None,
        "sla_basis_date": "2027-02-20T00:00:00+00:00",
        "sla_basis_source": "committed",
        "derived_status": "atRisk",
        "due_date": "2027-03-31T00:00:00+00:00",
        "jeopardy": True,
    }


# ===========================================================================
# R3.1 / R3.2 / R3.3 — reads and the siteId filter
# ===========================================================================


def test_orchestration__carries_the_recorded_site__reading_a_plan_item_reports_its_recorded_site() -> (
    None
):
    """R3.1: ``GET /job/{id}`` and the embedded ``job[]`` of
    ``GET /processFlow/{id}`` report ``siteId`` ``site-a`` for an item that
    recorded it."""
    with orch.caller_injection():
        job = orch.call("GET", f"{JOBS}/{ITEM_ID}")
        assert job.status == 200, job.body
        assert job.body["siteId"] == "site-a"

        plan = orch.call("GET", f"{PROCESS_FLOWS}/{PLAN_ID}")
        assert plan.status == 200, plan.body
        embedded = next(job for job in plan.body["job"] if job["id"] == ITEM_ID)
        assert embedded["siteId"] == "site-a"


def test_orchestration__carries_the_recorded_site__plan_items_are_filterable_by_site() -> (
    None
):
    """R3.2: the 12-item three-site plan filtered by ``siteId`` ``site-a``
    answers 200 with ``X-Total-Count`` 4 / ``X-Result-Count`` 4 and returns
    exactly the ``pilot-check``, ``cosmos-activate``, ``oso-activate`` and
    ``service-live`` items of ``site-a``, each reporting ``siteId`` ``site-a``
    (on both collection routes)."""
    _seed_three_site_plan()
    with orch.caller_injection():
        for path in (
            f"{JOBS}?siteId=site-a",
            f"{PROCESS_FLOWS}/{PLAN_ID}/job?siteId=site-a",
        ):
            result = orch.call("GET", path)
            assert result.status == 200, (path, result.body)
            assert result.headers["x-total-count"] == "4", path
            assert result.headers["x-result-count"] == "4", path
            assert {job["stepId"] for job in result.body} == set(SITE_STEPS), path
            assert all(job["siteId"] == "site-a" for job in result.body), path


def test_orchestration__carries_the_recorded_site__filtering_a_stored_without_site_plan_by_site_returns_no_items() -> (
    None
):
    """R3.2 edge (design › Test criteria edge cases): a plan stored without a
    site filtered by ``siteId`` matches 0 items."""
    conn = orch.dsql()
    conn.tables["orchestration_plan"] = []
    conn.tables["orchestration_plan_item"] = []
    conn.seed(
        "orchestration_plan",
        [
            {
                "id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "state": "active",
                "generation": 1,
                "jeopardy": False,
                "hold_reason": None,
                "cancellation_ref": None,
                "last_applied_revision_ref": None,
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )
    conn.tables["orchestration_plan_item"] = []
    row = {
        "id": ITEM_ID,
        "plan_id": PLAN_ID,
        "service_order_id": SERVICE_ORDER_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "service_order_item_id": SERVICE_ORDER_ITEM_ID,
        "pattern_id": orch.PATTERN_ID,
        "pattern_version": 1,
        "step_id": "pilot-check",
        "step_name": None,
        "site_id": None,
        "input_fingerprint": "f" * 64,
        "depends_on": [],
        "state": "pending",
        "ponr": False,
        "past_ponr": False,
        "attempt": 1,
        "execution_generation": 1,
        "execution_arn": None,
        "execution_name": None,
        "callback_id": None,
        "external_refs": {},
        "jeopardy": False,
        "jeopardy_raised_at": None,
        "due_date": "2026-12-31T00:00:00+00:00",
        "resume_state": None,
        "last_error": None,
        "state_changed_at": "2026-12-11T08:00:00+00:00",
        "created_at": "2026-12-11T08:00:00+00:00",
        "updated_at": "2026-12-11T08:00:00+00:00",
    }
    conn.seed("orchestration_plan_item", [row])
    with orch.caller_injection():
        for path in (
            f"{JOBS}?siteId=site-a",
            f"{PROCESS_FLOWS}/{PLAN_ID}/job?siteId=site-a",
        ):
            result = orch.call("GET", path)
            assert result.status == 200, (path, result.body)
            assert result.headers["x-total-count"] == "0", path
            assert result.headers["x-result-count"] == "0", path
            assert result.body == [], path


def test_orchestration__carries_the_recorded_site__an_item_without_a_recorded_site_reports_no_site() -> (
    None
):
    """R3.3: an item stored without a site reports no ``siteId`` attribute."""
    for row in orch.dsql().tables["orchestration_plan_item"]:
        if row["id"] == ITEM_ID:
            row["site_id"] = None
    with orch.caller_injection():
        result = orch.call("GET", f"{JOBS}/{ITEM_ID}")
        assert result.status == 200, result.body
        assert "siteId" not in result.body


# ===========================================================================
# R3.4 / R3.5 — the plan-item events
# ===========================================================================


def _assert_envelope(
    envelope: dict[str, Any],
    *,
    event_type: str,
    subject: str,
    state: str | None = None,
) -> None:
    assert envelope["specversion"] == "1.0"
    assert envelope["source"] == "urn:galaxy:orchestration"
    assert envelope["type"] == f"galaxy.orchestration.{event_type}"
    assert envelope["subject"] == subject
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"] == CORRELATION_ID
    assert envelope["id"] == envelope["data"]["eventId"]
    plan_item = envelope["data"]["event"]["planItem"]
    assert plan_item["id"] == subject
    if state is not None:
        assert plan_item["state"] == state


def test_orchestration__carries_the_recorded_site__plan_item_events_carry_the_items_site() -> (
    None
):
    """R3.4: the four site-declaring events carry ``siteId`` ``site-a`` with
    subject the item id and the extensions ``orderid``/``correlationid``."""
    row = _event_row(item_id=ITEM_ID, site_id="site-a", state="running")
    specs = [
        (
            "PlanItemStateChangeEvent",
            events.item_state_change_spec(row, previous_state="pending"),
        ),
        ("PlanItemDateChangeEvent", events.item_date_change_spec(row)),
        (
            "PlanItemAtRiskRaisedEvent",
            events.item_at_risk_raised_spec(row, reason="forecast-past-basis"),
        ),
        (
            "PlanItemAtRiskClearedEvent",
            events.item_at_risk_cleared_spec(row, reason="committed-date-extended"),
        ),
    ]
    for event_type, spec in specs:
        envelope = build_envelope(spec, correlation_id=CORRELATION_ID)
        _assert_envelope(envelope, event_type=event_type, subject=ITEM_ID)
        assert envelope["data"]["event"]["planItem"]["siteId"] == "site-a", event_type


def test_orchestration__carries_the_recorded_site__an_item_without_a_recorded_site_publishes_events_without_a_site() -> (
    None
):
    """R3.5: an item without a site publishes ``PlanItemStateChangeEvent``
    ``completed`` with subject the item id and no ``siteId`` attribute."""
    row = _event_row(item_id=ITEM_ID, site_id=None, state="completed")
    spec = events.item_state_change_spec(row, previous_state="running")
    envelope = build_envelope(spec, correlation_id=CORRELATION_ID)
    _assert_envelope(
        envelope,
        event_type="PlanItemStateChangeEvent",
        subject=ITEM_ID,
        state="completed",
    )
    assert "siteId" not in envelope["data"]["event"]["planItem"]
    assert "siteId" not in json.dumps(envelope)


# ===========================================================================
# R3.6 — the manual task read
# ===========================================================================


def test_orchestration__carries_the_recorded_site__a_manual_task_carries_its_items_site() -> (
    None
):
    """R3.6: ``GET /manualTask/{id}`` reports ``siteId`` ``site-a`` when copied
    from the item and no attribute when the item has none."""
    orch.seed_manual_task(orch.dsql(), site_id="site-a")
    with orch.caller_injection():
        got = orch.call("GET", f"{MANUAL_TASKS}/{orch.MANUAL_TASK_ID}")
        assert got.status == 200, got.body
        assert got.body["siteId"] == "site-a"
        assert got.body["planItemId"] == orch.ITEM_B_ID
        assert got.body["serviceOrderItemId"] == SERVICE_ORDER_ITEM_ID

        for row in orch.dsql().tables["orchestration_manual_task"]:
            if row["id"] == orch.MANUAL_TASK_ID:
                row["site_id"] = None
        none_task = orch.call("GET", f"{MANUAL_TASKS}/{orch.MANUAL_TASK_ID}")
        assert none_task.status == 200, none_task.body
        assert "siteId" not in none_task.body


# ===========================================================================
# R3.7 / R3.8 — the mapped work request and the simulator response
# ===========================================================================


def _outbound_payload(site_id: str | None) -> dict[str, Any]:
    return {
        "serviceOrderItemId": SERVICE_ORDER_ITEM_ID,
        "siteId": site_id,
        "serviceCharacteristic": [{"name": "bandwidthMbps", "value": 100}],
    }


def test_orchestration__carries_the_recorded_site__the_mapped_work_request_carries_the_site() -> (
    None
):
    """R3.7: the delivered ``cosmos`` activate request mapping renders
    ``siteId`` ``site-a`` into ``siteRef`` and the simulator answers 201 with
    ``siteRef`` ``site-a``."""
    expression = _mapping_expression("cosmos", "activate-req")
    mapped = _evaluate_mapping(expression, _outbound_payload("site-a"))
    assert mapped["siteRef"] == "site-a"
    assert mapped["orderItemRef"] == SERVICE_ORDER_ITEM_ID
    assert mapped["workType"] == "ott-security-activation"

    status, payload = _sim_call(
        "POST", sim.profile.accept_path, body=mapped, key="k-site-a"
    )
    assert status == 201, payload
    assert payload["siteRef"] == "site-a"
    assert payload["orderItemRef"] == SERVICE_ORDER_ITEM_ID
    assert str(payload["workOrderId"]).startswith("wo-")


def test_orchestration__carries_the_recorded_site__a_work_request_without_a_usable_site_is_refused() -> (
    None
):
    """R3.8: a work request with ``siteRef`` absent/null is refused 400 naming
    ``siteRef`` and creates no work record (absent → ``siteRef is required``;
    null → ``siteRef is invalid``)."""
    expression = _mapping_expression("cosmos", "activate-req")
    mapped = _evaluate_mapping(expression, _outbound_payload(None))
    assert mapped["siteRef"] is None

    null_status, null_payload = _sim_call(
        "POST", sim.profile.accept_path, body=mapped, key="k-null-site"
    )
    assert null_status == 400, null_payload
    assert null_payload["error"]["code"] == "INVALID_REQUEST"
    assert "siteRef" in null_payload["error"]["reason"]

    absent = {key: value for key, value in mapped.items() if key != "siteRef"}
    absent_status, absent_payload = _sim_call(
        "POST", sim.profile.accept_path, body=absent, key="k-absent-site"
    )
    assert absent_status == 400, absent_payload
    assert absent_payload["error"]["code"] == "INVALID_REQUEST"
    assert absent_payload["error"]["reason"] == "siteRef is required"

    # No work record was created by either refusal.
    list_status, listing = _sim_call("GET", sim.profile.accept_path)
    assert list_status == 200, listing
    assert listing[sim.profile.collection_key] == []


# ===========================================================================
# R4.3 / R4.4 — the service-catalog dry-run preview does not change
# ===========================================================================


def _four_step_pattern_steps() -> list[dict[str, Any]]:
    retry_sync = {
        "maxAttempts": 1,
        "initialInterval": "PT1S",
        "backoffCoefficient": 1.0,
        "maxInterval": "PT1S",
    }
    retry_activate = {
        "maxAttempts": 2,
        "initialInterval": "PT5S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT10S",
    }
    return [
        {
            "id": "pilot-check",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "listWork",
            "completionMode": "sync",
            "dependsOn": [],
            "retryPolicy": retry_sync,
            "timeout": "PT30M",
            "ponr": False,
        },
        {
            "id": "cosmos-activate",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "activateWork",
            "completionMode": "callback",
            "dependsOn": ["pilot-check"],
            "retryPolicy": retry_activate,
            "timeout": "PT30M",
            "ponr": False,
        },
        {
            "id": "oso-activate",
            "kind": "callSystem",
            "system": "oso",
            "operation": "activateWork",
            "completionMode": "callback",
            "dependsOn": ["pilot-check"],
            "retryPolicy": retry_activate,
            "timeout": "PT30M",
            "ponr": False,
        },
        {
            "id": "service-live",
            "name": "Service live",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "listWork",
            "completionMode": "sync",
            "dependsOn": ["oso-activate"],
            "retryPolicy": retry_sync,
            "timeout": "PT30M",
            "ponr": True,
        },
    ]


def _create_test_pattern(steps: list[dict[str, Any]], key: str) -> str:
    with _sc_caller():
        created = svc.call(
            "POST",
            SC_PATTERNS,
            headers={"Idempotency-Key": key},
            json_body={
                "serviceSpecification": {"id": str(svc.SPEC_CFS_ACTIVE_ID)},
                "dslVersion": "1.0",
                "steps": steps,
            },
        )
        assert created.status == 201, created.body
        pattern_id = created.body["id"]
        moved = svc.call(
            "PATCH",
            f"{SC_PATTERNS}/{pattern_id}",
            json_body={"lifecycleStatus": "test"},
            content_type="application/merge-patch+json",
        )
        assert moved.status == 200, moved.body
        assert moved.body["lifecycleStatus"] == "test"
    return pattern_id


def _dry_run(pattern_id: str, sites: list[str]) -> Any:
    with _sc_caller():
        return svc.call(
            "POST",
            f"{SC_PATTERNS}/{pattern_id}/dryRun",
            json_body={
                "sampleOrderItem": {
                    "productSpecificationVersionId": str(svc.PSV_ID),
                    "characteristics": {"bandwidthMbps": 1000},
                    "sites": [{"id": site} for site in sites],
                }
            },
        )


def test_orchestration__stored_plans_not_rewritten__the_dry_run_preview_of_a_pattern_with_no_fan_out_step_is_unchanged() -> (
    None
):
    """R4.3: a pattern in state ``test`` with no per-site fan-out step and a
    sample naming only ``site-a`` previews one item per step, every preview
    item reporting ``siteId`` null."""
    svc.reset_harness()
    pattern_id = _create_test_pattern(_four_step_pattern_steps(), "k-dry-no-fanout")
    result = _dry_run(pattern_id, ["site-a"])
    assert result.status == 200, result.body
    body = result.body
    assert body["dryRunValidated"] is True
    assert body["itemCount"] == 4 == len(body["items"])
    assert [item["stepId"] for item in body["items"]] == list(SITE_STEPS)
    assert all(item["siteId"] is None for item in body["items"])


def test_orchestration__stored_plans_not_rewritten__the_dry_run_preview_still_expands_a_fan_out_per_site() -> (
    None
):
    """R4.4: a pattern with a per-site fan-out step and a three-site sample
    previews one item of the repeated step per site, each reporting its own
    site; the fan-out join carries no site."""
    svc.reset_harness()
    retry = {
        "maxAttempts": 1,
        "initialInterval": "PT1S",
        "backoffCoefficient": 1.0,
        "maxInterval": "PT1S",
    }
    steps = [
        {
            "id": "design",
            "kind": "callSystem",
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": {
                "maxAttempts": 3,
                "initialInterval": "PT5S",
                "backoffCoefficient": 2.0,
                "maxInterval": "PT1M",
            },
            "timeout": "P2D",
            "ponr": False,
        },
        {
            "id": "per_site",
            "kind": "fanOut",
            "repeats": ["design"],
            "dependsOn": [],
            "retryPolicy": retry,
            "timeout": "P1D",
            "ponr": False,
        },
    ]
    pattern_id = _create_test_pattern(steps, "k-dry-fanout")
    result = _dry_run(pattern_id, ["site-A", "site-B", "site-C"])
    assert result.status == 200, result.body
    body = result.body
    design_items = [item for item in body["items"] if item["stepId"] == "design"]
    assert len(design_items) == 3
    assert {item["siteId"] for item in design_items} == {
        "site-A",
        "site-B",
        "site-C",
    }
    join = next(item for item in body["items"] if item["stepId"] == "per_site")
    assert join["siteId"] is None


# ===========================================================================
# R5.1 / R5.2 — the plan read omits processFlowSpecification
# ===========================================================================


def test_orchestration__plan_read__reading_a_plan_reports_no_process_flow_specification() -> (
    None
):
    """R5.1: the plan read reports ``id``, ``href``, ``@type``, ``state``,
    ``serviceOrderId``, ``productOrderId``, ``generation``, ``jeopardy`` and
    the embedded items, and carries no ``processFlowSpecification``."""
    with orch.caller_injection():
        result = orch.call("GET", f"{PROCESS_FLOWS}/{PLAN_ID}")
        assert result.status == 200, result.body
        body = result.body
        for field in (
            "id",
            "href",
            "@type",
            "state",
            "serviceOrderId",
            "productOrderId",
            "generation",
            "jeopardy",
            "job",
        ):
            assert field in body, f"plan read lacks {field}"
        assert "processFlowSpecification" not in body
        assert body["job"]


def test_orchestration__plan_read__selecting_the_optional_attribute_returns_no_value() -> (
    None
):
    """R5.2: ``fields=processFlowSpecification`` returns 200 with the plan's
    identity attributes and no ``processFlowSpecification`` value."""
    with orch.caller_injection():
        result = orch.call(
            "GET", f"{PROCESS_FLOWS}/{PLAN_ID}?fields=processFlowSpecification"
        )
        assert result.status == 200, result.body
        body = result.body
        for field in ("id", "href", "@type", "state"):
            assert field in body, f"identity attribute {field} missing"
        assert "processFlowSpecification" not in body


# ===========================================================================
# V-6 — description-only contract edit
# ===========================================================================


def _strip_descriptions(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key: _strip_descriptions(value)
            for key, value in node.items()
            if key != "description"
        }
    if isinstance(node, list):
        return [_strip_descriptions(item) for item in node]
    return node


def _git_base_contract(path: str, revision: str = "8e2f56b6") -> dict[str, Any] | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(ROOT), "show", f"{revision}:{path}"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover — git absent
        return None
    if completed.returncode != 0:
        return None
    return yaml.safe_load(completed.stdout)


def test_orchestration__contract_description_only_edit__changed_no_schema_operation_parameter_security_or_version() -> (
    None
):
    """V-6: the description-only edit changed no security scheme, operation,
    parameter, ``required``, type or version — every operation still declares
    the delivered ``security`` (top-level bearerJWT)."""
    openapi_path = "contracts/openapi/orchestration.yaml"
    asyncapi_path = "contracts/asyncapi/orchestration.yaml"
    openapi_doc = yaml.safe_load((ROOT / openapi_path).read_text())
    asyncapi_doc = yaml.safe_load((ROOT / asyncapi_path).read_text())

    assert openapi_doc["openapi"].startswith("3.1.")
    assert openapi_doc["info"]["version"] == "1.2.0"
    assert asyncapi_doc["info"]["version"] == "1.1.0"

    # Security scheme and global security unchanged.
    assert openapi_doc["security"] == [{"bearerJWT": []}]
    assert set(openapi_doc["components"]["securitySchemes"]) == {"bearerJWT"}
    operations = 0
    for path, methods in openapi_doc["paths"].items():
        for method, operation in methods.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            operations += 1
            assert operation.get("security", openapi_doc["security"]) == [
                {"bearerJWT": []}
            ], f"{method.upper()} {path} lost the delivered security"
    assert operations == 18

    # The widened descriptions did not change the siteId property shapes.
    job_site = openapi_doc["components"]["schemas"]["Job"]["properties"]["siteId"]
    task_site = openapi_doc["components"]["schemas"]["ManualTask"]["properties"][
        "siteId"
    ]
    for prop in (job_site, task_site):
        assert prop["type"] == ["string", "null"]
        assert prop.get("description")
    assert "siteId" not in openapi_doc["components"]["schemas"]["Job"].get(
        "required", []
    )
    assert "siteId" not in openapi_doc["components"]["schemas"]["ManualTask"].get(
        "required", []
    )

    # AsyncAPI envelopes keep orderid/correlationid required on every message.
    for name, message in asyncapi_doc["components"]["messages"].items():
        required = message["payload"]["required"]
        assert "orderid" in required and "correlationid" in required, name

    # The base-revision comparison proves the edit is description-only: with
    # every `description` removed the documents are deeply identical.
    for path, current in ((openapi_path, openapi_doc), (asyncapi_path, asyncapi_doc)):
        base = _git_base_contract(path)
        if base is None:
            continue
        assert _strip_descriptions(current) == _strip_descriptions(base), path
