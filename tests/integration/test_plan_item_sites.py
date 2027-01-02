"""Local integration tests for ``bind-plan-items-to-their-site`` (task 4.2).

The real orchestration router / domain services / durable plan-item execution
run in-process over the delivered harnesses (``orchestration_wsgi.py``,
``service_catalog_wsgi.py``, ``fulfillment_simulator_wsgi.py``) and the
Durable Functions SDK's local ``DurableFunctionTestRunner`` (``skip_time``
virtual clock — no sleeps). No real AWS, no network.

Covered (one named test per scenario / verification item):

- R1.1 the three-site order builds 12 items, 4 per site ``site-a``/``site-b``/
  ``site-c``; R1.2 the coordinator's async build and the sync trigger record
  the same sites and create no second plan; R1.3 fan-out branch site
  precedence and a multi-site join without a site; R1.4 a multi-site item's
  items have no site; R1.5 a no-site item's items have no site; duplicate
  ``place`` entries bind the site once;
- R2.1 an amendment adds ``soi-9`` items recording ``site-d``, existing items
  keep theirs and generation increments; R2.2 an added multi-site item has no
  site; R2.3 an in-place amend keeps the recorded site while the
  ``revisionAmended`` audit old/new ``siteId`` records the changed place;
  R2.4 a duplicate revision notification and a sync amendment change nothing;
- R3.2 filtering the built plan by ``siteId``; R3.6 the manual task created
  for an item records its site (and none for a site-less item); R3.7 the
  outbound work request to ``cosmos`` carries ``siteId`` ``site-a`` and the
  mapped work request is accepted 201 with ``siteRef`` ``site-a``; R3.8 a
  no-site item → vendor 400 → hub ``target-4xx`` non-retryable → fallout (one
  open fallout task, one ``PlanItemFalloutEvent`` with no ``siteId``, audit,
  no retry loop; operator ``retry`` repeats once and returns to fallout;
  ``compensate`` before PONR cancels the item);
- R4.1 a stored-without-site plan reads back unchanged; R4.2 a duplicate
  build does not fill in a missing site; R4.3/R4.4 the dry-run preview is
  unchanged;
- V-2 hostile/invalid site values refused 400 ``InvalidSample`` with zero
  plan/item/outbox statements; V-7 the hub mapping stays data-only and
  encoded; V-8 the no-site fallout path; V-9 no fake-DSQL ``UPDATE`` names
  ``site_id`` across build, amendment, duplicate trigger, duplicate revision
  and fallout retry; V-11 a command body carrying ``siteId`` is 400 naming
  the key and stores nothing; NFR one write transaction per build / amendment
  and zero extra hub or upstream calls.

Run (from the repository root)::

    uv run pytest tests/integration/test_plan_item_sites.py -q
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import sys
import uuid
from collections.abc import Iterator
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "services" / "integration-hub" / "src"))

# Snapshot the shared process environment before importing the contract
# harnesses: their module-level os.environ.setdefault calls and the
# SimulatorHarness constructor set defaults for this module alone. The module
# restores this snapshot immediately after its harness setup and re-applies the
# captured delta only inside this module's autouse fixture, so collecting this
# file cannot leak env into other test modules (M-3, run a831cca0).
_ENV_BEFORE_HARNESS_IMPORTS = dict(os.environ)

import orchestration_wsgi as orch
import service_catalog_wsgi as svc
from aws_durable_execution_sdk_python_testing import (
    DurableFunctionTestRunner,
)
from fulfillment_simulator_wsgi import (
    SENTINEL_API_KEY,
    create_state_table,
)
from fulfillment_simulator_wsgi import (
    Harness as SimulatorHarness,
)
from galaxy_common import scheduling_config
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
)
from galaxy_common.secrets import assert_no_secrets
from galaxy_common.testing import make_api_event
from orchestration import (
    commands,
    coordinator,
    deps,
    item_execution,
    plan_builder,
)
from orchestration.hub_client import (
    HubError,
    HubInvokeResult,
    HubPollResult,
)

BASE = "/tmf-api/processFlowManagement/v4"
PROCESS_FLOWS = f"{BASE}/processFlow"
JOBS = f"{BASE}/job"
MANUAL_TASKS = f"{BASE}/manualTask"
TRIGGER = f"{BASE}/planBuildingTrigger"
SC_BASE = "/tmf-api/serviceCatalogManagement/v5"
SC_PATTERNS = f"{SC_BASE}/fulfillmentPattern"

PLAN_ID = orch.PLAN_ID
ITEM_ID = orch.ITEM_ID
PRODUCT_ORDER_ID = orch.PRODUCT_ORDER_ID
SERVICE_ORDER_ID = orch.SERVICE_ORDER_ID
SERVICE_ORDER_ITEM_ID = orch.SERVICE_ORDER_ITEM_ID
SPEC_ID = orch.SPEC_ID
PATTERN_ID = orch.PATTERN_ID

SITES = ("site-a", "site-b", "site-c")
SITE_STEPS = ("pilot-check", "cosmos-activate", "oso-activate", "service-live")

SIM_TABLE = "cosmos-simulator-state-plan-sites-int"
SIM_SPEC = ROOT / "contracts" / "openapi" / "simulators" / "cosmos.yaml"
SC_IDEMPOTENCY_TABLE = "galaxy-idempotency-sc-contract"

# ---------------------------------------------------------------------------
# AWS credential hygiene and harness environment scoping
# (the contract harnesses set fake credentials/environment via
# os.environ.setdefault at import; scope them to this module's fixtures so
# collection and other test modules see the unchanged process environment)
# ---------------------------------------------------------------------------

_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

sim = SimulatorHarness(
    system_id="cosmos",
    src_path=ROOT / "simulators" / "cosmos" / "src",
    spec_path=SIM_SPEC,
    table_name=SIM_TABLE,
)

# The harness defaults delta (imports + the SimulatorHarness constructor) is
# re-applied only inside this module's autouse fixture.
_HARNESS_ENV: dict[str, str | None] = {
    key: os.environ.get(key)
    for key in set(os.environ) | set(_ENV_BEFORE_HARNESS_IMPORTS)
    if os.environ.get(key) != _ENV_BEFORE_HARNESS_IMPORTS.get(key)
}
# Restore the shared process environment immediately; module collection must
# not mutate it (M-3).
for _key in set(os.environ) | set(_ENV_BEFORE_HARNESS_IMPORTS):
    if _key in _ENV_BEFORE_HARNESS_IMPORTS:
        os.environ[_key] = _ENV_BEFORE_HARNESS_IMPORTS[_key]
    else:
        os.environ.pop(_key, None)


@pytest.fixture(scope="module", autouse=True)
def _harness_environment() -> Iterator[None]:
    """Re-apply the harness-default environment for this module's tests and
    restore the caller's environment afterwards (so collection and later test
    modules keep their environment unchanged; M-3)."""
    previous = {key: os.environ.get(key) for key in _HARNESS_ENV}
    for key, value in _HARNESS_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class _FixedSchedulingDefaults:
    """Fixed shipped scheduling defaults so no test reaches SSM."""

    def __init__(self) -> None:
        self._defaults = parse_scheduling_defaults(
            json.dumps({"defaultLeadTimeDays": 14, "atRiskWindowDays": 0})
        )

    def get(self) -> SchedulingDefaults:
        return self._defaults


@pytest.fixture(scope="module", autouse=True)
def _moto_tables_and_credentials(_harness_environment: None) -> Iterator[None]:
    """The orchestration / service-catalog idempotency tables and the
    simulator state table under one moto backend; the harness-default
    environment is applied and restored by ``_harness_environment``."""
    import boto3
    from moto import mock_aws

    saved = {key: os.environ.pop(key, None) for key in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    try:
        with orch.idempotency_table_env(), mock_aws():
            client = boto3.client("dynamodb", region_name="us-east-2")
            for name in (orch.IDEMPOTENCY_TABLE, SC_IDEMPOTENCY_TABLE):
                client.create_table(
                    TableName=name,
                    KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                    AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                    BillingMode="PAY_PER_REQUEST",
                )
            create_state_table(
                boto3.resource("dynamodb", region_name="us-east-2"), SIM_TABLE
            )
            yield
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)


def _clear_idempotency_table(name: str = orch.IDEMPOTENCY_TABLE) -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=name)["Table"]
    key_attrs = [key["AttributeName"] for key in desc["KeySchema"]]
    start_key: dict[str, Any] | None = None
    while True:
        kwargs: dict[str, Any] = {"TableName": name}
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        response = client.scan(**kwargs)
        for item in response.get("Items", []):
            client.delete_item(TableName=name, Key={attr: item[attr] for attr in key_attrs})
        start_key = response.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    """Fresh fakes, empty idempotency store, simulator run state reset, fixed
    scheduling defaults and the orchestration caller injection."""
    orch.reset_harness()
    _clear_idempotency_table(orch.IDEMPOTENCY_TABLE)
    sim.reset_harness()
    scheduling_config.set_scheduling_defaults_reader(_FixedSchedulingDefaults())
    try:
        with orch.caller_injection():
            yield
    finally:
        scheduling_config.reset_scheduling_defaults_reader()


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


@contextlib.contextmanager
def _sc_idempotency_env() -> Iterator[None]:
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = SC_IDEMPOTENCY_TABLE
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
        else:
            os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _assert_tmf_error(result: Any, status: int, reason: str | None = None) -> None:
    assert result.status == status, (result.status, result.body)
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"
    if reason is not None:
        assert result.body["reason"] == reason, result.body


def _outbox_rows() -> list[dict[str, Any]]:
    return list(orch.dsql().tables.get("orchestration_outbox", []))


def _clear_build_tables() -> None:
    conn = orch.dsql()
    for table in (
        "orchestration_plan",
        "orchestration_plan_item",
        "orchestration_outbox",
        "orchestration_plan_revision",
        "orchestration_audit_record",
        "orchestration_fallout_task",
        "orchestration_manual_task",
    ):
        conn.tables[table] = []


def _seed_product_order() -> None:
    orch.product_ordering().orders[PRODUCT_ORDER_ID] = {
        "id": PRODUCT_ORDER_ID,
        "href": f"/tmf-api/productOrderingManagement/v5/productOrder/{PRODUCT_ORDER_ID}",
        "@type": "ProductOrder",
        "state": "inProgress",
        "creationDate": "2027-01-15T00:00:00Z",
        "requestedCompletionDate": "2027-03-31T00:00:00Z",
        "expectedCompletionDate": "2027-02-20T00:00:00Z",
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {"id": SPEC_ID},
                },
            }
        ],
    }


def _four_step_steps() -> list[dict[str, Any]]:
    """The spec's four-step pattern (R1.1) with no per-site fan-out group."""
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
            "pollInterval": "PT5S",
            "dependsOn": ["pilot-check"],
            "retryPolicy": retry_activate,
            "timeout": "PT30M",
            "jeopardyAfter": "PT18S",
            "ponr": False,
        },
        {
            "id": "oso-activate",
            "kind": "callSystem",
            "system": "oso",
            "operation": "activateWork",
            "completionMode": "callback",
            "pollInterval": "PT5S",
            "dependsOn": ["pilot-check"],
            "retryPolicy": retry_activate,
            "timeout": "PT30M",
            "jeopardyAfter": "PT18S",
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


def _fan_out_steps() -> list[dict[str, Any]]:
    """The per-site fan-out pattern (notify → per-site join → activate)."""
    retry = {
        "maxAttempts": 3,
        "initialInterval": "PT30S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT15M",
    }
    return [
        {
            "id": "notify",
            "kind": "manualTask",
            "assigneeRole": "orderOperations",
            "taskType": "notifyCustomer",
            "dependsOn": [],
            "retryPolicy": retry,
            "timeout": "P3D",
            "ponr": False,
        },
        {
            "id": "per-site",
            "kind": "fanOut",
            "repeats": ["activate"],
            "dependsOn": ["notify"],
            "retryPolicy": retry,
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
            "retryPolicy": retry,
            "timeout": "P10D",
            "ponr": False,
        },
    ]


def _default_three_step_steps() -> list[dict[str, Any]]:
    retry = {
        "maxAttempts": 3,
        "initialInterval": "PT30S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT15M",
    }
    return [
        {
            "id": "design-connectivity",
            "kind": "callSystem",
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": retry,
            "timeout": "P10D",
            "ponr": False,
        },
        {
            "id": "activate-security",
            "name": "Service live",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "activateService",
            "completionMode": "callback",
            "dependsOn": ["design-connectivity"],
            "retryPolicy": retry,
            "timeout": "P10D",
            "ponr": True,
        },
        {
            "id": "start-billing",
            "kind": "callSystem",
            "system": "nrm",
            "operation": "startCharging",
            "completionMode": "sync",
            "dependsOn": ["activate-security"],
            "retryPolicy": retry,
            "timeout": "P3D",
            "ponr": False,
        },
    ]


def _configure_build(
    *,
    steps: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | None = None,
) -> None:
    """Wire the harness fakes for a fresh plan build."""
    _clear_build_tables()
    orch.catalog().spec_refs[SPEC_ID] = PATTERN_ID
    orch.catalog().patterns[PATTERN_ID] = orch.resolved_pattern(
        version=1, steps=steps or _four_step_steps()
    )
    orch.upstream().orders[SERVICE_ORDER_ID] = orch.service_order(
        items=items or _three_site_items(),
        requested_completion_date="2027-03-31T00:00:00+00:00",
    )
    _seed_product_order()


def _three_site_items() -> list[dict[str, Any]]:
    return [
        orch.service_order_item(item_id="soi-a", spec_id=SPEC_ID, sites=["site-a"]),
        orch.service_order_item(item_id="soi-b", spec_id=SPEC_ID, sites=["site-b"]),
        orch.service_order_item(item_id="soi-c", spec_id=SPEC_ID, sites=["site-c"]),
    ]


def _trigger(key: str = "k-trigger-sites") -> Any:
    return orch.call(
        "POST",
        TRIGGER,
        headers={"Idempotency-Key": key},
        json_body={"serviceOrderId": SERVICE_ORDER_ID},
    )


def _amend(plan_id: str = PLAN_ID, *, revision_ref: str = "rev-2", key: str = "k-amend") -> Any:
    return orch.call(
        "POST",
        f"{PROCESS_FLOWS}/{plan_id}/amendment",
        headers={"Idempotency-Key": key},
        json_body={"revisionRef": revision_ref},
    )


def _update_statements_naming_site_id() -> list[str]:
    return [
        sql
        for sql, _params in orch.dsql().executed
        if sql.lstrip().upper().startswith("UPDATE") and "site_id" in sql.lower()
    ]


def _seed_running_plan(
    *,
    existing: list[tuple[str, str | None]],
    added: list[dict[str, Any]] | None = None,
    old_characteristics: dict[str, Any] | None = None,
    changed_soi: dict[str, Any] | None = None,
) -> None:
    """A running plan with one waiting item per existing ``(soi_id, site)``
    pair (each carrying the fingerprint of its service order item) and the
    post-revision service order that adds ``added``.

    ``changed_soi`` replaces the service order item of the first existing
    entry (the in-place amendment leg)."""
    plan_template = copy.deepcopy(orch.dsql().tables["orchestration_plan"][0])
    item_template = copy.deepcopy(orch.dsql().tables["orchestration_plan_item"][0])
    _clear_build_tables()
    plan_row = {
        **plan_template,
        "id": PLAN_ID,
        "service_order_id": SERVICE_ORDER_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "state": "active",
        "generation": 1,
        "jeopardy": False,
        "hold_reason": None,
        "cancellation_ref": None,
        "last_applied_revision_ref": None,
        "acceptance_date": "2027-01-15T00:00:00+00:00",
        "lead_time_days": 14,
    }
    orch.dsql().seed("orchestration_plan", [plan_row])

    existing_sois: list[dict[str, Any]] = []
    for index, (soi_id, site) in enumerate(existing):
        soi = orch.service_order_item(
            item_id=soi_id,
            spec_id=SPEC_ID,
            sites=[site] if site is not None else None,
            characteristics=old_characteristics,
            product_order_item_id="1",
        )
        existing_sois.append(soi)
        row = {
            **item_template,
            "id": f"pi-{index + 1}",
            "plan_id": PLAN_ID,
            "service_order_id": SERVICE_ORDER_ID,
            "product_order_id": PRODUCT_ORDER_ID,
            "service_order_item_id": soi_id,
            "pattern_id": PATTERN_ID,
            "pattern_version": 1,
            "step_id": "design-connectivity",
            "step_name": None,
            "site_id": site,
            "input_fingerprint": plan_builder.input_fingerprint(soi),
            "input_values": plan_builder.input_values(soi),
            "depends_on": [],
            "state": "waiting",
            "ponr": False,
            "past_ponr": False,
            "attempt": 1,
            "execution_generation": 1,
            "started_execution_generation": 1,
            "started_attempt": 1,
            "execution_arn": None,
            "execution_name": f"pi-{index + 1}-g1-a1",
            "callback_id": "cb-pi-1" if index == 0 else None,
            "external_refs": {},
            "jeopardy": False,
            "jeopardy_raised_at": None,
            "due_date": None,
            "resume_state": None,
            "last_error": None,
            "state_changed_at": "2026-12-11T09:00:00+00:00",
            "created_at": "2026-12-11T08:00:00+00:00",
            "updated_at": "2026-12-11T09:00:00+00:00",
        }
        orch.dsql().seed("orchestration_plan_item", [row])

    all_sois = list(existing_sois)
    if changed_soi is not None:
        all_sois[0] = changed_soi
    if added:
        all_sois.extend(added)
    orch.catalog().spec_refs[SPEC_ID] = PATTERN_ID
    orch.catalog().patterns[PATTERN_ID] = orch.resolved_pattern(
        version=1, steps=_default_three_step_steps()
    )
    _seed_product_order()
    orch.upstream().orders[SERVICE_ORDER_ID] = orch.service_order(
        items=all_sois,
        requested_completion_date="2027-03-31T00:00:00+00:00",
    )


def _load_items() -> list[dict[str, Any]]:
    return list(orch.dsql().tables.get("orchestration_plan_item", []))


def _audit_rows(action: str) -> list[dict[str, Any]]:
    return [
        row
        for row in orch.dsql().tables.get("orchestration_audit_record", [])
        if row.get("action") == action
    ]


class _TransactionCounter:
    """FakeDSQL proxy counting transaction() entries and INSERTing ones."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.transactions = 0
        self.write_transactions = 0
        self._inserts = 0
        self._in_txn = False
        self.callers: list[str] = []

    def execute(self, sql: str, params: Any = None) -> Any:
        if self._in_txn and sql.lstrip().upper().startswith("INSERT"):
            self._inserts += 1
        return self._conn.execute(sql, params)

    def transaction(self) -> Any:
        counter = self
        import traceback

        stack = traceback.extract_stack()[-7:-1]
        self.callers.append(" < ".join(f"{f.name}:{f.lineno}" for f in stack))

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
                tb: object,
            ) -> Any:
                counter._in_txn = False
                if counter._inserts:
                    counter.write_transactions += 1
                return self._inner.__exit__(exc_type, exc, tb)

        return _Txn()


class _CountingProvider:
    def __init__(self, conn: _TransactionCounter) -> None:
        self.conn = conn

    def connect(self) -> _TransactionCounter:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


# ---------------------------------------------------------------------------
# Simulator / mapping helpers for R3.7 / R3.8 / V-7
# ---------------------------------------------------------------------------


def _demo_mapping_expression(system_id: str, suffix: str) -> str:
    name = "demo_walking_skeleton_plan_sites_int"
    if name not in sys.modules:
        spec = spec_from_file_location(
            name, ROOT / "scripts" / "demo-walking-skeleton.py"
        )
        assert spec is not None and spec.loader is not None
        module = module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    demo = sys.modules[name]
    for body in demo._mapping_bodies(system_id):
        if body["id"] == f"{system_id}-{suffix}":
            return str(body["expression"])
    raise AssertionError(f"no mapping {system_id}-{suffix}")


def _evaluate_mapping(expression: str, data: Any) -> Any:
    from integration_hub import mappings

    return mappings.evaluate_expression(expression, data, timeout_ms=2000)


def _sim_call(
    method: str,
    path: str,
    *,
    body: Any = None,
    key: str | None = None,
) -> tuple[int, Any]:
    headers = {"X-Api-Key": SENTINEL_API_KEY}
    if key is not None:
        headers["Idempotency-Key"] = key
    event = make_api_event(method=method, path=path, headers=headers, body=body)
    result = sim._handler()(event, None)
    status = int(result["statusCode"])
    payload = json.loads(result["body"]) if result.get("body") else None
    return status, payload


class _SimulatorHubClient:
    """The integration-hub seam backed by the delivered mapping expression and
    the real cosmos simulator: orchestration payload -> mapped work request ->
    simulator response -> hub result (non-retryable ``target-4xx`` on 400)."""

    def __init__(self, mapping_expression: str) -> None:
        self.mapping_expression = mapping_expression
        self.invokes: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self.resolutions: list[dict[str, Any]] = []
        self.mapped_bodies: list[dict[str, Any]] = []

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
        callback_id: str | None = None,
    ) -> HubInvokeResult:
        self.invokes.append(
            {
                "systemId": system_id,
                "operation": operation,
                "payload": dict(payload),
                "idempotencyKey": idempotency_key,
                "correlationId": correlation_id,
                "callbackId": callback_id,
            }
        )
        mapped = _evaluate_mapping(self.mapping_expression, payload)
        self.mapped_bodies.append(mapped)
        status, body = _sim_call(
            "POST", sim.profile.accept_path, body=mapped, key=idempotency_key
        )
        if status == 201:
            ref = str(body[sim.profile.external_ref_field])
            return HubInvokeResult(
                status="accepted", external_ref=ref, data=None, error=None
            )
        if status == 400:
            error = (body or {}).get("error") or {}
            return HubInvokeResult(
                status="failed",
                external_ref=None,
                data=None,
                error=HubError(
                    retryable=False,
                    code="target-4xx",
                    message=str(error.get("reason") or "target refused"),
                ),
            )
        raise AssertionError(f"unexpected simulator status {status}: {body}")

    def poll(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> HubPollResult:
        self.polls.append(
            {
                "systemId": system_id,
                "operation": operation,
                "externalRef": external_ref,
                "correlationId": correlation_id,
            }
        )
        return HubPollResult(status="pending", data=None, error=None)

    def resolve_capability(
        self, *, capability: str, context: dict[str, str], instant: str
    ) -> Any:
        self.resolutions.append(
            {"capability": capability, "context": context, "instant": instant}
        )
        raise AssertionError("capability resolution called from item execution")


# ---------------------------------------------------------------------------
# Durable runner helpers
# ---------------------------------------------------------------------------


def _new_runner() -> DurableFunctionTestRunner:
    return DurableFunctionTestRunner(
        handler=item_execution.handler, skip_time=True, poll_interval=0.05
    )


def _wait_callback(runner: Any, arn: str, name: str, timeout: float = 5.0) -> str:
    try:
        return str(runner.wait_for_callback(arn, name=name, timeout=timeout))
    except TimeoutError as exc:
        pytest.fail(f"expected durable callback {name!r} never appeared: {exc}")


def _wait_result(runner: Any, arn: str, timeout: float = 10.0) -> Any:
    try:
        return runner.wait_for_result(arn, timeout=timeout)
    except TimeoutError as exc:
        pytest.fail(f"durable execution did not complete: {exc}")


def _result_payload() -> bytes:
    return json.dumps(
        {
            "kind": "result",
            "externalRef": "ext-1",
            "confirmationId": "c1",
            "data": {},
            "error": None,
        }
    ).encode()


def _control_payload(command: str) -> bytes:
    return json.dumps({"kind": "control", "command": command}).encode()


def _durable_payload(**overrides: Any) -> str:
    payload = {"planItemId": ITEM_ID, "executionGeneration": 1, "attempt": 1}
    payload.update(overrides)
    return json.dumps(payload)


def _single_cosmos_step(*, ponr: bool = False) -> dict[str, Any]:
    return {
        "id": "cosmos-activate",
        "kind": "callSystem",
        "system": "cosmos",
        "operation": "activateWork",
        "completionMode": "callback",
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT30S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT15M",
        },
        "timeout": "P10D",
        "pollInterval": "PT1M",
        "jeopardyAfter": "P7D",
        "ponr": ponr,
    }


def _capability_step(
    *, capability: str = "provisionDevice", timeout: str = "P10D", jeopardy_after: str | None = "P7D"
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "id": "activate",
        "kind": "callSystem",
        "capability": capability,
        "dependsOn": [],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT30S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT15M",
        },
        "timeout": timeout,
        "ponr": False,
    }
    if jeopardy_after is not None:
        step["jeopardyAfter"] = jeopardy_after
    return step


def _seed_plan_item_for_execution(
    *,
    site_id: str | None,
    step_id: str = "cosmos-activate",
    state: str = "running",
    pattern_steps: list[dict[str, Any]] | None = None,
    capability: str | None = None,
    adapter_kind: str | None = None,
    service_order_item_id: str = "soi-1",
    upstream_sites: list[str] | None = None,
) -> dict[str, Any]:
    """Seed one plan item (the coordinator-started item) for the durable local
    runner and wire the catalog/upstream fakes it reads."""
    conn = orch.dsql()
    template = copy.deepcopy(conn.tables["orchestration_plan_item"][0])
    plan_template = copy.deepcopy(conn.tables["orchestration_plan"][0])
    conn.tables["orchestration_plan"] = [
        {
            **plan_template,
            "id": PLAN_ID,
            "service_order_id": SERVICE_ORDER_ID,
            "product_order_id": PRODUCT_ORDER_ID,
            "state": "active",
            "generation": 1,
            "jeopardy": False,
        }
    ]
    conn.tables["orchestration_outbox"] = []
    conn.tables["orchestration_audit_record"] = []
    conn.tables["orchestration_fallout_task"] = []
    conn.tables["orchestration_manual_task"] = []
    conn.tables["orchestration_plan_item"] = []
    row = {
        **template,
        "id": ITEM_ID,
        "plan_id": PLAN_ID,
        "service_order_id": SERVICE_ORDER_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "service_order_item_id": service_order_item_id,
        "pattern_id": PATTERN_ID,
        "pattern_version": 1,
        "step_id": step_id,
        "step_name": None,
        "site_id": site_id,
        "input_fingerprint": None,
        "input_values": None,
        "depends_on": [],
        "state": state,
        "ponr": False,
        "past_ponr": False,
        "attempt": 1,
        "execution_generation": 1,
        "started_execution_generation": 1,
        "started_attempt": 1,
        "execution_arn": None,
        "execution_name": f"{ITEM_ID}-g1-a1",
        "callback_id": None,
        "external_refs": {},
        "jeopardy": False,
        "jeopardy_raised_at": None,
        "due_date": None,
        "resume_state": None,
        "last_error": None,
        "state_changed_at": "2026-12-11T09:00:00+00:00",
        "created_at": "2026-12-11T08:00:00+00:00",
        "updated_at": "2026-12-11T09:00:00+00:00",
        "capability_name": capability,
        "adapter_kind": adapter_kind,
        "adapter_id": None,
        "routing_rule_id": None,
        "resolved_system_id": None,
        "resolved_operation": None,
        "resolved_completion_mode": None,
        "resolved_at": "2026-12-20T00:00:00+00:00" if capability else None,
        "manual_task_id": None,
        "completion_data": None,
    }
    conn.seed("orchestration_plan_item", [row])
    orch.catalog().patterns[PATTERN_ID] = orch.resolved_pattern(
        version=1, steps=pattern_steps or [_single_cosmos_step()]
    )
    orch.upstream().orders[SERVICE_ORDER_ID] = orch.service_order(
        items=[
            orch.service_order_item(
                item_id=service_order_item_id,
                spec_id=SPEC_ID,
                sites=upstream_sites or ["site-a"],
                characteristics={"bandwidthMbps": 100},
            )
        ]
    )
    return row


def _load_item() -> dict[str, Any]:
    return next(
        row for row in orch.dsql().tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )


def _outbox_of_type(event_type: str) -> list[dict[str, Any]]:
    return [
        row
        for row in orch.dsql().tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == f"galaxy.orchestration.{event_type}"
    ]


# ===========================================================================
# R1 — plan build records every item's site
# ===========================================================================


def test_orchestration__plan_item_records_its_site__a_plan_built_for_single_site_service_order_items_records_each_items_site() -> (
    None
):
    """R1.1: the three-site order builds 12 items — four steps for each of
    ``site-a``/``site-b``/``site-c`` — and reading the plan reports ``siteId``
    on each item."""
    _configure_build()
    result = _trigger(key="k-r11")
    assert result.status == 200, result.body
    plan_id = result.body["id"]

    items = _load_items()
    assert len(items) == 12
    expected_steps = set(SITE_STEPS)
    for soi_id, site in (("soi-a", "site-a"), ("soi-b", "site-b"), ("soi-c", "site-c")):
        site_items = [item for item in items if item["service_order_item_id"] == soi_id]
        assert len(site_items) == 4
        assert {item["step_id"] for item in site_items} == expected_steps
        assert {item["site_id"] for item in site_items} == {site}
    per_site: dict[str | None, int] = {}
    for item in items:
        per_site[item["site_id"]] = per_site.get(item["site_id"], 0) + 1
    assert per_site == {"site-a": 4, "site-b": 4, "site-c": 4}

    plan = orch.call("GET", f"{PROCESS_FLOWS}/{plan_id}")
    assert plan.status == 200, plan.body
    assert len(plan.body["job"]) == 12
    assert {job["siteId"] for job in plan.body["job"]} == set(SITES)


def test_orchestration__plan_item_records_its_site__the_asynchronous_build_and_the_synchronous_trigger_record_the_same_sites() -> (
    None
):
    """R1.2: the coordinator's async build records the sites; the synchronous
    trigger afterwards returns the original plan with the same recorded sites
    and creates no second plan."""
    _configure_build()
    detail = {
        "specversion": "1.0",
        "datacontenttype": "application/json",
        "correlationid": "corr-async-sites",
        "id": "evt-service-order-create-sites",
        "source": "urn:galaxy:service-ordering",
        "type": "galaxy.service-ordering.ServiceOrderCreateEvent",
        "subject": SERVICE_ORDER_ID,
        "orderid": PRODUCT_ORDER_ID,
        "data": {
            "eventId": "evt-service-order-create-sites",
            "eventType": "ServiceOrderCreateEvent",
            "event": {"id": SERVICE_ORDER_ID},
        },
    }
    record = {
        "messageId": "msg-so-sites",
        "body": json.dumps({"detail": detail}),
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": (
            "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-orchestration-so"
        ),
    }
    async_result = coordinator.handler({"Records": [record]}, None)
    assert async_result == {"batchItemFailures": []}
    first_items = _load_items()
    assert len(first_items) == 12
    first_sites = sorted(
        (item["service_order_item_id"], item["step_id"], item["site_id"])
        for item in first_items
    )
    assert {entry[2] for entry in first_sites} == set(SITES)
    first_plan_id = orch.dsql().tables["orchestration_plan"][0]["id"]
    assert len(orch.dsql().tables["orchestration_plan"]) == 1

    sync_result = _trigger(key="k-r12-sync")
    assert sync_result.status == 200, sync_result.body
    assert sync_result.body["id"] == first_plan_id
    second_items = _load_items()
    assert len(second_items) == 12
    second_sites = sorted(
        (item["service_order_item_id"], item["step_id"], item["site_id"])
        for item in second_items
    )
    assert second_sites == first_sites
    assert len(orch.dsql().tables["orchestration_plan"]) == 1
    create_events = _outbox_of_type("OrchestrationPlanCreateEvent")
    assert len(create_events) == 1
    assert create_events[0]["payload"]["subject"] == first_plan_id


def test_orchestration__plan_item_records_its_site__a_fan_out_branch_site_takes_precedence_over_the_service_order_items_sites() -> (
    None
):
    """R1.3: the fan-out members ``activate@site-a``/``@site-b``/``@site-c``
    record their branch site; the ``per-site`` join item records no site
    because its service order item names several sites."""
    _configure_build(
        steps=_fan_out_steps(),
        items=[
            orch.service_order_item(
                spec_id=SPEC_ID, sites=["site-a", "site-b", "site-c"]
            )
        ],
    )
    result = _trigger(key="k-r13")
    assert result.status == 200, result.body
    items = _load_items()
    assert len(items) == 5
    activate = {item["site_id"] for item in items if item["step_id"] == "activate"}
    assert activate == set(SITES)
    join = next(item for item in items if item["step_id"] == "per-site")
    assert join["site_id"] is None
    notify = next(item for item in items if item["step_id"] == "notify")
    assert notify["site_id"] is None


def test_orchestration__plan_item_records_its_site__an_item_whose_service_order_item_names_several_sites_has_no_site() -> (
    None
):
    """R1.4: every item of a multi-site service order item under a pattern
    with no fan-out step records no site (no site chosen from the three)."""
    _configure_build(
        items=[
            orch.service_order_item(
                spec_id=SPEC_ID, sites=["site-a", "site-b", "site-c"]
            )
        ],
    )
    result = _trigger(key="k-r14")
    assert result.status == 200, result.body
    items = _load_items()
    assert len(items) == 4
    assert {item["site_id"] for item in items} == {None}


def test_orchestration__plan_item_records_its_site__an_item_whose_service_order_item_names_no_site_has_no_site() -> (
    None
):
    """R1.5: a no-site service order item under a non-fan-out pattern builds
    four items, every one recording no site and nothing invented."""
    _configure_build(items=[orch.service_order_item(spec_id=SPEC_ID)])
    result = _trigger(key="k-r15")
    assert result.status == 200, result.body
    items = _load_items()
    assert len(items) == 4
    assert {item["site_id"] for item in items} == {None}


def test_orchestration__plan_item_records_its_site__duplicate_place_entries_bind_the_site_once() -> (
    None
):
    """Review focus: a service order item naming the same site twice in
    different ``place`` entries (``id`` then ``code``) records ``site-a`` once
    (the de-duplicated ``sites_of`` counts one site)."""
    soi = orch.service_order_item(spec_id=SPEC_ID, sites=["site-a"])
    soi["service"]["place"].append({"code": "site-a"})
    _configure_build(items=[soi])
    result = _trigger(key="k-duplicate-place")
    assert result.status == 200, result.body
    items = _load_items()
    assert len(items) == 4
    assert {item["site_id"] for item in items} == {"site-a"}


# ===========================================================================
# R2 — amendment-added items record their site by the same rule
# ===========================================================================


def test_orchestration__amendment_added_item_records_site__an_amendment_adds_items_that_record_their_site() -> (
    None
):
    """R2.1: an amendment adding ``soi-9`` naming ``site-d`` records
    ``site-d`` on the added items, keeps the existing items' sites and
    increments the plan generation; no hub call is made."""
    _seed_running_plan(
        existing=[("soi-1", "site-a"), ("soi-2", "site-b"), ("soi-3", "site-c")],
        added=[
            orch.service_order_item(item_id="soi-9", spec_id=SPEC_ID, sites=["site-d"])
        ],
    )
    result = _amend(key="k-r21")
    assert result.status == 200, result.body
    assert result.body["generation"] == 2
    assert result.body["lastAppliedRevisionRef"] == "rev-2"

    items = _load_items()
    assert len(items) == 6
    added_items = [item for item in items if item["service_order_item_id"] == "soi-9"]
    assert len(added_items) == 3
    assert {item["site_id"] for item in added_items} == {"site-d"}
    existing_sites = {
        item["service_order_item_id"]: item["site_id"]
        for item in items
        if item["service_order_item_id"] != "soi-9"
    }
    assert existing_sites == {"soi-1": "site-a", "soi-2": "site-b", "soi-3": "site-c"}
    assert orch.hub().resolutions == []
    assert orch.hub().invokes == []
    assert _update_statements_naming_site_id() == []


def test_orchestration__amendment_added_item_records_site__an_amendment_added_item_for_several_sites_stays_without_a_site() -> (
    None
):
    """R2.2: an added item naming ``site-d`` and ``site-e`` records no site;
    nothing is chosen from the two."""
    _seed_running_plan(
        existing=[("soi-1", "site-a"), ("soi-2", "site-b")],
        added=[
            orch.service_order_item(
                item_id="soi-9", spec_id=SPEC_ID, sites=["site-d", "site-e"]
            )
        ],
    )
    result = _amend(key="k-r22")
    assert result.status == 200, result.body
    assert result.body["generation"] == 2
    added_items = [item for item in _load_items() if item["service_order_item_id"] == "soi-9"]
    assert len(added_items) == 3
    assert {item["site_id"] for item in added_items} == {None}


def test_orchestration__amendment_added_item_records_site__an_amendment_does_not_rewrite_the_recorded_site_of_an_existing_item() -> (
    None
):
    """R2.3 (review focus): ``pi-1`` stored without a site because its service
    order item named three sites; a revision changing the item's place amends
    it in place — ``pi-1`` still records no site, the ``revisionAmended``
    audit old/new ``siteId`` shows ``site-a`` → ``site-z``, and no UPDATE
    names ``site_id``."""
    old_soi = orch.service_order_item(
        item_id="soi-1",
        spec_id=SPEC_ID,
        sites=["site-a", "site-b", "site-c"],
        product_order_item_id="1",
    )
    new_soi = orch.service_order_item(
        item_id="soi-1",
        spec_id=SPEC_ID,
        sites=["site-z"],
        product_order_item_id="1",
    )
    _seed_running_plan(
        existing=[("soi-1", None)],
        changed_soi=new_soi,
    )
    # Re-stamp pi-1 with the OLD service order item's build inputs (the diff
    # baseline), keeping its stored site NULL.
    pi1 = next(item for item in _load_items() if item["id"] == "pi-1")
    pi1["input_fingerprint"] = plan_builder.input_fingerprint(old_soi)
    pi1["input_values"] = plan_builder.input_values(old_soi)
    pi1["site_id"] = None

    result = _amend(key="k-r23")
    assert result.status == 200, result.body
    assert result.body["generation"] == 2

    item = next(row for row in _load_items() if row["id"] == "pi-1")
    assert item["site_id"] is None  # the recorded site is never rewritten
    assert item["input_fingerprint"] == plan_builder.input_fingerprint(old_soi)
    assert item["input_values"] == plan_builder.input_values(old_soi)
    assert _update_statements_naming_site_id() == []
    # The amendment sent the in-place amend control callback to the waiting
    # execution.
    callbacks = orch.lambda_client().callbacks
    assert len(callbacks) == 1
    assert callbacks[0]["CallbackId"] == "cb-pi-1"
    assert json.loads(callbacks[0]["Result"]) == {"kind": "control", "command": "amend"}

    amended = _audit_rows("revisionAmended")
    assert len(amended) == 1
    assert amended[0]["entity_id"] == "pi-1"
    assert amended[0]["old_values"] == {"siteId": "site-a"}
    assert amended[0]["new_values"] == {"siteId": "site-z"}
    assert amended[0]["context"]["generation"] == 2
    assert amended[0]["context"]["revisionRef"] == "rev-2"


def test_orchestration__amendment_added_item_records_site__a_duplicate_revision_notification_leaves_the_added_items_sites_unchanged() -> (
    None
):
    """R2.4: after the revision that added ``soi-9``'s items is applied, the
    redelivered revision notification and a repeated sync amendment change
    nothing — the plan is not diffed twice, the added items keep ``site-d``
    and no further item is added."""
    _seed_running_plan(
        existing=[("soi-1", "site-a"), ("soi-2", "site-b"), ("soi-3", "site-c")],
        added=[
            orch.service_order_item(item_id="soi-9", spec_id=SPEC_ID, sites=["site-d"])
        ],
    )
    first = _amend(key="k-r24-first")
    assert first.status == 200, first.body

    replay = commands.apply_amendment(PLAN_ID, "rev-2", correlation_id="corr-replay")
    assert replay.status == "already-applied"

    duplicate = _amend(key="k-r24-second")
    assert duplicate.status == 200, duplicate.body
    assert duplicate.body["generation"] == 2

    items = _load_items()
    assert len(items) == 6
    added_items = [item for item in items if item["service_order_item_id"] == "soi-9"]
    assert len(added_items) == 3
    assert {item["site_id"] for item in added_items} == {"site-d"}
    revisions = orch.dsql().tables.get("orchestration_plan_revision", [])
    assert len(revisions) == 1
    assert len(_outbox_rows()) == 1
    assert _update_statements_naming_site_id() == []


def test_orchestration__amendment_added_item_records_site__an_amendment_keeps_one_revision_transaction_and_zero_extra_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NFR: the binding adds no SQL statement, network call or transaction —
    the amendment keeps its load read plus one revision write transaction and
    calls only the service order, product order and pattern reads it already
    made (zero hub calls)."""
    _seed_running_plan(
        existing=[("soi-1", "site-a")],
        added=[
            orch.service_order_item(item_id="soi-9", spec_id=SPEC_ID, sites=["site-d"])
        ],
    )
    transactions: list[str] = []
    real_transaction = commands.db.transaction

    def counting_transaction(work: Any, **kwargs: Any) -> Any:
        transactions.append("transaction")
        return real_transaction(work, **kwargs)

    monkeypatch.setattr(commands.db, "transaction", counting_transaction)
    outcome = commands.apply_amendment(PLAN_ID, "rev-2", correlation_id="corr-nfr")
    transaction_count = len(transactions)
    monkeypatch.setattr(commands.db, "transaction", real_transaction)

    assert outcome.status == "applied"
    assert transaction_count == 2  # the load read + the one revision write
    revision_inserts = [
        sql
        for sql, _params in orch.dsql().executed
        if "INSERT INTO orchestration_plan_revision" in sql
    ]
    assert len(revision_inserts) == 1
    assert orch.upstream().calls == [SERVICE_ORDER_ID]
    assert orch.product_ordering().calls == [PRODUCT_ORDER_ID]
    assert orch.catalog().spec_calls == [SPEC_ID]
    assert orch.hub().resolutions == []
    assert orch.hub().invokes == []
    added_items = [item for item in _load_items() if item["service_order_item_id"] == "soi-9"]
    assert {item["site_id"] for item in added_items} == {"site-d"}


# ===========================================================================
# R3.2 / R3.6 — reads / filter / manual task at integration level
# ===========================================================================


def test_orchestration__carries_the_recorded_site__plan_items_are_filterable_by_site() -> (
    None
):
    """R3.2: after the build, filtering by ``siteId`` ``site-a`` on both
    collection routes returns 200 with ``X-Total-Count`` 4 / ``X-Result-Count``
    4 and exactly the four ``site-a`` steps, each reporting ``siteId``
    ``site-a``."""
    _configure_build()
    result = _trigger(key="k-r32")
    assert result.status == 200, result.body
    plan_id = result.body["id"]
    for path in (
        f"{JOBS}?siteId=site-a",
        f"{PROCESS_FLOWS}/{plan_id}/job?siteId=site-a",
    ):
        filtered = orch.call("GET", path)
        assert filtered.status == 200, (path, filtered.body)
        assert filtered.headers["x-total-count"] == "4", path
        assert filtered.headers["x-result-count"] == "4", path
        assert {job["stepId"] for job in filtered.body} == set(SITE_STEPS), path
        assert all(job["siteId"] == "site-a" for job in filtered.body), path


@pytest.mark.parametrize("site_id", ["site-a", None])
def test_orchestration__carries_the_recorded_site__a_manual_task_carries_its_items_site(
    site_id: str | None,
) -> None:
    """R3.6: the manual task created for an item recording ``site-a`` exists
    open and its read reports ``siteId`` ``site-a`` with the plan-item, order
    and service-order-item references; an item with no site yields a task
    with no ``siteId``."""
    _seed_plan_item_for_execution(
        site_id=site_id,
        step_id="activate",
        pattern_steps=[_capability_step()],
        capability="provisionDevice",
        adapter_kind="manual",
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
    )
    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_durable_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-manual-task")

        item = _load_item()
        assert item["state"] == "waiting"
        assert item["adapter_kind"] == "manual"
        task_id = item["manual_task_id"]
        assert task_id

        got = orch.call("GET", f"{MANUAL_TASKS}/{task_id}")
        assert got.status == 200, got.body
        assert got.body["state"] == "open"
        assert got.body["planItemId"] == ITEM_ID
        assert got.body["planId"] == PLAN_ID
        assert got.body["serviceOrderItemId"] == SERVICE_ORDER_ITEM_ID
        if site_id is None:
            assert "siteId" not in got.body
        else:
            assert got.body["siteId"] == site_id

        completed = orch.call(
            "POST",
            f"{MANUAL_TASKS}/{task_id}/completion",
            headers={"Idempotency-Key": "k-manual-complete"},
            json_body={"completionData": {"serialNumber": "SN-1"}},
        )
        assert completed.status == 200, completed.body
        runner.send_callback_success(
            callback_id,
            result=json.dumps(
                {"kind": "result", "source": "manualTask", "manualTaskId": task_id}
            ).encode(),
        )
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"


# ===========================================================================
# R3.7 / R3.8 / V-7 / V-8 / V-9 — outbound request, refusal, fallout, writes
# ===========================================================================


def test_orchestration__carries_the_recorded_site__the_work_request_sent_to_an_external_system_carries_the_site() -> (
    None
):
    """R3.7: an item recording ``site-a`` sends the hub payload
    ``{serviceOrderItemId, siteId: site-a, serviceCharacteristic}``; the
    delivered ``cosmos`` mapping renders ``siteRef`` ``site-a``; the simulator
    answers 201 with ``siteRef`` ``site-a`` and the item completes."""
    expression = _demo_mapping_expression("cosmos", "activate-req")
    bridge = _SimulatorHubClient(expression)
    deps.set_hub_client(bridge)
    _seed_plan_item_for_execution(site_id="site-a")

    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_durable_payload(), execution_timeout=15)
        callback_id = _wait_callback(runner, arn, "wait-for-completion")
        assert len(bridge.invokes) == 1
        invoke = bridge.invokes[0]
        assert invoke["systemId"] == "cosmos"
        assert invoke["operation"] == "activateWork"
        assert invoke["idempotencyKey"] == f"{ITEM_ID}-a1"
        payload = invoke["payload"]
        assert set(payload) == {
            "serviceOrderItemId",
            "siteId",
            "serviceCharacteristic",
        }
        assert payload["serviceOrderItemId"] == SERVICE_ORDER_ITEM_ID
        assert payload["siteId"] == "site-a"

        mapped = bridge.mapped_bodies[0]
        assert mapped["siteRef"] == "site-a"
        assert mapped["orderItemRef"] == SERVICE_ORDER_ITEM_ID
        assert mapped["workType"] == "ott-security-activation"

        item = _load_item()
        assert item["external_refs"]["externalRef"].startswith("wo-")

        # The simulator work record carries siteRef site-a (via the harness).
        status, listing = _sim_call("GET", sim.profile.accept_path)
        assert status == 200, listing
        works = listing[sim.profile.collection_key]
        assert len(works) == 1
        assert works[0]["siteRef"] == "site-a"
        assert works[0]["orderItemRef"] == SERVICE_ORDER_ITEM_ID

        runner.send_callback_success(callback_id, result=_result_payload())
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    final = _load_item()
    assert final["state"] == "completed"
    assert final["site_id"] == "site-a"


def test_orchestration__carries_the_recorded_site__an_item_with_no_site_is_refused_by_the_system_and_becomes_fallout() -> (
    None
):
    """R3.8 / V-8 / V-9: an item stored without a site (the service order still
    names ``site-a`` — the stored column is the source) sends ``siteId`` null;
    the mapped request carries no usable ``siteRef``; the simulator answers 400
    naming ``siteRef``; the hub returns it as the non-retryable ``target-4xx``;
    the one fallout transaction writes item ``fallout``, exactly one open
    fallout task (redacted reason, no secrets), one ``PlanItemFalloutEvent``
    with no ``siteId`` and one ``stateChange`` audit, then waits on the
    operator. Operator ``retry`` repeats once (attempt 2, new idempotency key)
    and returns to fallout — no loop; ``compensate`` before PONR cancels the
    item. No ``UPDATE`` executed by the path names ``site_id``."""
    expression = _demo_mapping_expression("cosmos", "activate-req")
    bridge = _SimulatorHubClient(expression)
    deps.set_hub_client(bridge)
    _seed_plan_item_for_execution(site_id=None, upstream_sites=["site-a"])

    runner = _new_runner()
    with runner:
        arn = runner.run_async(input=_durable_payload(), execution_timeout=20)
        op_callback = _wait_callback(runner, arn, "wait-for-operator", timeout=15)

        # One invoke only: the non-retryable failure did not retry the step.
        assert len(bridge.invokes) == 1
        invoke = bridge.invokes[0]
        assert invoke["idempotencyKey"] == f"{ITEM_ID}-a1"
        assert "siteId" in invoke["payload"]
        assert invoke["payload"]["siteId"] is None
        mapped = bridge.mapped_bodies[0]
        assert mapped["siteRef"] is None

        item = _load_item()
        assert item["state"] == "fallout"
        assert item["site_id"] is None
        assert item["last_error"] is not None
        assert "siteRef" in item["last_error"]

        # Exactly one open fallout task from the one fallout transaction.
        tasks = orch.dsql().tables.get("orchestration_fallout_task", [])
        open_tasks = [task for task in tasks if task["state"] == "open"]
        assert len(open_tasks) == 1
        task = open_tasks[0]
        assert task["item_id"] == ITEM_ID
        assert task["plan_id"] == PLAN_ID
        assert task["product_order_id"] == PRODUCT_ORDER_ID
        assert task["service_order_id"] == SERVICE_ORDER_ID
        assert "siteRef" in (task["failure_reason"] or "")
        assert len(task["failure_reason"]) <= 500
        assert_no_secrets(
            {"failureReason": task["failure_reason"]}, context="fallout failure reason"
        )
        assert task["failure_code"] is None
        assert task["attempts"] == 1
        assert set(task["payload"]) == {"stepId", "reason"}

        # One PlanItemFalloutEvent outbox row, carrying no siteId, and one
        # stateChange audit row.
        fallout_events = _outbox_of_type("PlanItemFalloutEvent")
        assert len(fallout_events) == 1
        envelope = fallout_events[0]["payload"]
        assert envelope["subject"] == ITEM_ID
        assert envelope["orderid"] == PRODUCT_ORDER_ID
        assert "siteId" not in json.dumps(envelope)
        assert envelope["data"]["event"]["planItem"]["state"] == "fallout"
        audits = [
            row
            for row in _audit_rows("stateChange")
            if row.get("entity_type") == "planItem" and row.get("entity_id") == ITEM_ID
        ]
        assert any(row["new_values"].get("state") == "fallout" for row in audits)

        # The simulator created no work record for the refusal.
        list_status, listing = _sim_call("GET", sim.profile.accept_path)
        assert list_status == 200, listing
        assert listing[sim.profile.collection_key] == []

        # Operator retry: attempt 2, new idempotency key, refused once again,
        # back to fallout and waiting — no further invoke loop.
        runner.send_callback_success(op_callback, result=_control_payload("retry"))
        op_callback2 = _wait_callback(runner, arn, "wait-for-operator-r1", timeout=15)
        item = _load_item()
        assert item["state"] == "fallout"
        assert item["attempt"] == 2
        assert item["site_id"] is None
        assert len(bridge.invokes) == 2
        first, second = bridge.invokes
        assert first["idempotencyKey"] == f"{ITEM_ID}-a1"
        assert second["idempotencyKey"] == f"{ITEM_ID}-a2-r1"
        assert second["payload"]["siteId"] is None

        # Operator compensate before PONR: the empty saga cancels the item.
        runner.send_callback_success(op_callback2, result=_control_payload("compensate"))
        result = _wait_result(runner, arn)
        assert result.status.name == "SUCCEEDED"
    final = _load_item()
    assert final["state"] == "cancelled"
    assert final["site_id"] is None
    assert result.get_step("compensate-finalize") is not None
    cancelled_events = [
        row["payload"]
        for row in _outbox_of_type("PlanItemStateChangeEvent")
        if row["payload"]["data"]["event"]["planItem"]["state"] == "cancelled"
    ]
    assert len(cancelled_events) == 1
    assert "siteId" not in json.dumps(cancelled_events[0])
    assert _update_statements_naming_site_id() == []


def test_threat_model__v7__the_hub_mapping_stays_data_only_and_encoded() -> None:
    """V-7: with site ``site-a`` the mapped body carries ``siteRef: site-a``,
    the ``listWork`` query is ``siteRef=site-a`` with the host still the
    registered simulator host, a value needing encoding is quoted with
    ``quote(value, safe="")``, the substituted URL passes the SSRF guard and
    the hub receives no ``systemId``/``operation`` derived from payload data."""
    from integration_hub import invoke as hub_invoke
    from integration_hub import ssrf as hub_ssrf

    payload = {
        "serviceOrderItemId": SERVICE_ORDER_ITEM_ID,
        "siteId": "site-a",
        "serviceCharacteristic": [{"name": "bandwidthMbps", "value": 100}],
    }
    # The orchestration payload carries no systemId/operation field at all.
    assert set(payload) == {"serviceOrderItemId", "siteId", "serviceCharacteristic"}
    assert "systemId" not in payload and "operation" not in payload

    # The delivered cosmos request mapping is a data-only JSONata object
    # construction over the payload values.
    expression = _demo_mapping_expression("cosmos", "activate-req")
    mapped = _evaluate_mapping(expression, payload)
    assert mapped == {
        "workType": "ott-security-activation",
        "orderItemRef": SERVICE_ORDER_ITEM_ID,
        "siteRef": "site-a",
    }

    # listWork declares queryParams {"siteRef": "siteId"} in the delivered
    # registry entry; the query builder quotes the value with safe="".
    demo = sys.modules["demo_walking_skeleton_plan_sites_int"]
    entry = demo._registry_entry_body(
        argparse_namespace(), "cosmos", "arn:aws:secretsmanager:us-east-2:000000000000:secret:dry-run", "arn:aws:secretsmanager:us-east-2:000000000000:secret:dry-run"
    )
    list_work = next(op for op in entry["operations"] if op["name"] == "listWork")
    assert list_work["queryParams"] == {"siteRef": "siteId"}
    query = hub_invoke._build_query_string(
        query_params=list_work["queryParams"], payload={"siteId": "site-a"}
    )
    assert query == "?siteRef=site-a"

    # A value needing encoding is percent-encoded (quote(value, safe="")) and
    # can never add a parameter or change the host.
    hostile_query = hub_invoke._build_query_string(
        query_params=list_work["queryParams"],
        payload={"siteId": "//evil.example.com/x&y=1"},
    )
    assert hostile_query == "?siteRef=%2F%2Fevil.example.com%2Fx%26y%3D1"
    base_url = "https://cosmos-sim.test"
    target_url = base_url.rstrip("/") + "/v1/workOrders" + query

    def public_resolver(host: str, port: int | None) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    # The fully-substituted URL passes the SSRF guard with the host pinned to
    # the registered simulator host.
    hub_ssrf.validate_url(
        target_url, registered_host="cosmos-sim.test", resolver=public_resolver
    )
    assert target_url.startswith("https://cosmos-sim.test/v1/workOrders?siteRef=site-a")
    assert "cosmos-sim.test" in target_url.split("?", 1)[0]
    assert "evil.example.com" not in hostile_query.split("=", 1)[0]

    # The delivered hub code substitutes systemId/operation from the request
    # model, never from payload data, and validates the substituted URL.
    source = (ROOT / "services" / "integration-hub" / "src" / "integration_hub" / "invoke.py").read_text()
    assert 'target_url = base_url.rstrip("/") + substituted_path + query_string' in source
    assert "ssrf.validate_url(" in source
    assert "registered_host=ssrf.parse_url(base_url).host" in source
    assert "quote(value, safe=\"\")" in source
    assert 'payload.get("systemId")' not in source
    assert 'payload.get("operation")' not in source
    assert 'payload["systemId"]' not in source
    assert 'payload["operation"]' not in source
    assert "request.systemId" in source
    assert "request.operation" in source


def argparse_namespace() -> Any:
    """A minimal config namespace for the demo registry entry builder."""
    import argparse

    return argparse.Namespace(
        cosmos_sim_url="https://cosmos.execute-api.us-east-2.amazonaws.com/_sim/cosmos",
        oso_sim_url="https://oso.execute-api.us-east-2.amazonaws.com/_sim/oso",
    )


# ===========================================================================
# R4 — stored plans are not rewritten; duplicate build; dry-run unchanged
# ===========================================================================


def test_orchestration__stored_plans_not_rewritten__a_plan_stored_without_sites_reads_back_unchanged() -> (
    None
):
    """R4.1: a plan stored without sites (including the items of a service
    order item naming ``site-a``) reads back unchanged — every item reports
    no site, the item count is unchanged and nothing is written; the
    ``siteId`` filter matches 0."""
    conn = orch.dsql()
    plan_shape = copy.deepcopy(conn.tables["orchestration_plan"][0])
    item_shape = copy.deepcopy(conn.tables["orchestration_plan_item"][0])
    conn.tables["orchestration_plan"] = [
        {**plan_shape, "id": PLAN_ID, "state": "active", "generation": 1}
    ]
    conn.tables["orchestration_plan_item"] = [
        {
            **item_shape,
            "id": f"stored-{index}",
            "plan_id": PLAN_ID,
            "service_order_id": SERVICE_ORDER_ID,
            "service_order_item_id": "soi-1",
            "site_id": None,
            "step_id": step,
        }
        for index, step in enumerate(SITE_STEPS)
    ]
    conn.tables["orchestration_outbox"] = []
    conn.executed.clear()

    for path in (
        f"{PROCESS_FLOWS}/{PLAN_ID}",
        f"{JOBS}?siteId=site-a",
        f"{PROCESS_FLOWS}/{PLAN_ID}/job",
    ):
        result = orch.call("GET", path)
        assert result.status == 200, (path, result.body)
        if path.endswith(f"/{PLAN_ID}"):
            jobs = result.body["job"]
            assert len(jobs) == 4
            assert all("siteId" not in job for job in jobs)
        elif "siteId=" in path:
            assert result.headers["x-total-count"] == "0"
            assert result.body == []
        else:
            assert len(result.body) == 4
            assert all("siteId" not in job for job in result.body)

    assert len(conn.tables["orchestration_plan_item"]) == 4
    assert conn.tables["orchestration_outbox"] == []
    writes = [
        sql
        for sql, _params in conn.executed
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes == []


def test_orchestration__stored_plans_not_rewritten__a_duplicate_build_does_not_fill_in_a_missing_site() -> (
    None
):
    """R4.2: a plan exists for ``so-1`` whose items were stored without a site;
    the synchronous trigger returns the original plan with the same items
    still without a site, no second plan is created and no event is published."""
    item_shape = copy.deepcopy(orch.dsql().tables["orchestration_plan_item"][0])
    conn = orch.dsql()
    conn.tables["orchestration_plan_item"] = [
        {**item_shape, "id": "stored-1", "plan_id": PLAN_ID, "site_id": None, "step_id": "pilot-check"}
    ]
    conn.tables["orchestration_outbox"] = []
    conn.executed.clear()

    _configure_build_items_only_single_site()
    result = _trigger(key="k-r42")
    assert result.status == 200, result.body
    assert result.body["id"] == PLAN_ID

    items = _load_items()
    assert len(items) == 1
    assert items[0]["site_id"] is None
    assert len(orch.dsql().tables["orchestration_plan"]) == 1
    assert _outbox_of_type("OrchestrationPlanCreateEvent") == []
    inserts = [
        sql
        for sql, _params in conn.executed
        if "INSERT INTO orchestration_plan" in sql or "INSERT INTO orchestration_plan_item" in sql
    ]
    assert inserts == []


def _configure_build_items_only_single_site() -> None:
    """Wire the upstream/catalog/product-order fakes without clearing the
    existing stored plan (the duplicate-build scenario)."""
    orch.catalog().spec_refs[SPEC_ID] = PATTERN_ID
    orch.catalog().patterns[PATTERN_ID] = orch.resolved_pattern(
        version=1, steps=_four_step_steps()
    )
    orch.upstream().orders[SERVICE_ORDER_ID] = orch.service_order(
        items=[orch.service_order_item(spec_id=SPEC_ID, sites=["site-a"])],
        requested_completion_date="2027-03-31T00:00:00+00:00",
    )
    _seed_product_order()


def test_orchestration__stored_plans_not_rewritten__the_dry_run_preview_is_unchanged() -> (
    None
):
    """R4.3/R4.4 (integration): the service-catalog dry-run preview is
    unchanged — ``siteId`` null on every non-fan-out item with a one-site
    sample, and one item per site for a fan-out step with a three-site
    sample."""
    retry_sync = {
        "maxAttempts": 1,
        "initialInterval": "PT1S",
        "backoffCoefficient": 1.0,
        "maxInterval": "PT1S",
    }
    four_step = _four_step_steps()
    fanout = [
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
            "retryPolicy": retry_sync,
            "timeout": "P1D",
            "ponr": False,
        },
    ]
    svc.reset_harness()
    with _sc_caller(), _sc_idempotency_env():
        _clear_idempotency_table(SC_IDEMPOTENCY_TABLE)
        pattern_ids = []
        for key, steps in (("k-int-dry-no-fanout", four_step), ("k-int-dry-fanout", fanout)):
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
            pattern_ids.append(pattern_id)

        def dry_run(pattern_id: str, sites: list[str]) -> Any:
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

        no_fanout = dry_run(pattern_ids[0], ["site-a"])
        assert no_fanout.status == 200, no_fanout.body
        assert no_fanout.body["itemCount"] == 4
        assert [item["stepId"] for item in no_fanout.body["items"]] == list(SITE_STEPS)
        assert all(item["siteId"] is None for item in no_fanout.body["items"])

        fan_out_preview = dry_run(pattern_ids[1], ["site-A", "site-B", "site-C"])
        assert fan_out_preview.status == 200, fan_out_preview.body
        design_items = [
            item for item in fan_out_preview.body["items"] if item["stepId"] == "design"
        ]
        assert len(design_items) == 3
        assert {item["siteId"] for item in design_items} == {
            "site-A",
            "site-B",
            "site-C",
        }


# ===========================================================================
# V-2, V-11, NFR — hostile input, mass assignment, one-transaction build
# ===========================================================================

HOSTILE_SITE_VALUES = [
    "x'; DROP TABLE orchestration_plan; --",
    "https://169.254.169.254/",
    "site=1&x=2",
    "../../etc",
    "site a",
    'site"a',
    "a" * 65,
]


@pytest.mark.parametrize("hostile", HOSTILE_SITE_VALUES)
def test_threat_model__v2__hostile_place_values_are_refused_400_invalid_sample_with_zero_rows(
    hostile: str,
) -> None:
    """V-2: a hostile/invalid site in ``service.place`` fails 400 TMF
    ``InvalidSample`` with zero plan/item/outbox statements executed and no
    rows stored. (R-7 accepts ``.``/``..`` as grammar-valid identifiers — see
    the R-7 test in ``tests/security/test_plan_item_sites.py``.)"""
    _configure_build(
        items=[orch.service_order_item(spec_id=SPEC_ID, sites=[hostile])]
    )
    conn = orch.dsql()
    conn.executed.clear()
    result = _trigger(key=f"k-v2-{uuid.uuid4().hex[:8]}")
    _assert_tmf_error(result, 400, "InvalidSample")
    assert conn.tables.get("orchestration_plan", []) == []
    assert conn.tables.get("orchestration_plan_item", []) == []
    assert conn.tables.get("orchestration_outbox", []) == []
    for sql, _params in conn.executed:
        upper = sql.lstrip().upper()
        assert not upper.startswith("INSERT INTO ORCHESTRATION_PLAN")
        assert not upper.startswith("INSERT INTO ORCHESTRATION_PLAN_ITEM")
        assert not upper.startswith("INSERT INTO ORCHESTRATION_OUTBOX")
        assert hostile not in sql


def test_threat_model__v2__more_than_one_hundred_distinct_sites_is_refused_400_invalid_sample() -> (
    None
):
    """V-2: > 100 distinct sites in one service order item is refused 400
    ``InvalidSample`` before any row is written (MAX_SITES)."""
    sites = [f"s{i:03d}" for i in range(101)]
    _configure_build(items=[orch.service_order_item(spec_id=SPEC_ID, sites=sites)])
    conn = orch.dsql()
    conn.executed.clear()
    result = _trigger(key="k-v2-too-many-sites")
    _assert_tmf_error(result, 400, "InvalidSample")
    assert conn.tables.get("orchestration_plan", []) == []
    assert conn.tables.get("orchestration_plan_item", []) == []
    assert conn.tables.get("orchestration_outbox", []) == []


@pytest.mark.parametrize(
    ("path_kind", "body"),
    [
        ("trigger", {"serviceOrderId": SERVICE_ORDER_ID}),
        ("amendment", {"revisionRef": "rev-2"}),
    ],
)
def test_threat_model__v11__a_command_body_carrying_site_id_is_400_naming_the_key_and_stores_nothing(
    path_kind: str, body: dict[str, Any]
) -> None:
    """V-11: a command body carrying ``siteId`` (mass assignment) is 400 TMF
    naming the key, stores nothing and writes no outbox row."""
    if path_kind == "amendment":
        _seed_running_plan(existing=[("soi-1", "site-a")])
    else:
        _configure_build()
    conn = orch.dsql()
    payload = {**body, "siteId": "site-evil"}
    path = TRIGGER if path_kind == "trigger" else f"{PROCESS_FLOWS}/{PLAN_ID}/amendment"
    before_plans = len(conn.tables.get("orchestration_plan", []))
    before_items = len(conn.tables.get("orchestration_plan_item", []))
    before_outbox = len(_outbox_rows())
    result = orch.call(
        "POST",
        path,
        headers={"Idempotency-Key": "k-v11"},
        json_body=payload,
    )
    _assert_tmf_error(result, 400, "InvalidInput")
    assert "siteId" in (result.body.get("message") or result.body.get("reason") or "")
    assert len(conn.tables.get("orchestration_plan", [])) == before_plans
    assert len(conn.tables.get("orchestration_plan_item", [])) == before_items
    assert len(_outbox_rows()) == before_outbox
    assert orch.published_envelopes() == []


def test_orchestration__plan_item_records_its_site__build_keeps_one_write_transaction_and_makes_no_extra_calls() -> (
    None
):
    """NFR: the binding is one in-memory comparison per expanded item — the
    build keeps its pre-check read, the one write transaction (the only
    INSERTing one) and the post-commit outbox mark, with one service-order
    read, one product-order read and zero hub calls."""
    _configure_build()
    counter = _TransactionCounter(orch.dsql())
    deps.set_provider(_CountingProvider(counter))

    result = _trigger(key="k-nfr-build")
    assert result.status == 200, result.body
    items = _load_items()
    assert len(items) == 12
    # One write transaction (the only INSERTing one); the route also runs the
    # pre-existing authorization scope read before the domain (so four total:
    # auth scope read + pre-check read + write + post-commit outbox mark).
    assert counter.write_transactions == 1
    assert counter.transactions == 4, counter.callers
    assert sum("publish_rows" in caller for caller in counter.callers) == 1
    assert orch.upstream().calls == [SERVICE_ORDER_ID]
    assert orch.product_ordering().calls == [PRODUCT_ORDER_ID]
    assert orch.hub().resolutions == []
    assert orch.hub().invokes == []
    assert _update_statements_naming_site_id() == []
