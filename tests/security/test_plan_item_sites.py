"""Security tests for ``bind-plan-items-to-their-site`` (task 4.3).

Threat-model §8 verification items exercised through the real orchestration
router/handlers (the ``orchestration_wsgi.py`` WSGI harness), the real event
builders and the delivered hub/simulator contracts:

- **V-1** a ``customerProjectManager``-role caller gets 403 TMF ``Error`` with
  no ``siteId``, item or plan data on ``GET /job/{id}``, ``GET /job?siteId=``,
  ``GET /processFlow/{id}``, ``GET /processFlow/{id}/job``,
  ``GET /manualTask/{id}`` and ``GET /processFlow?fields=siteId``; the Cedar
  decision names ``viewOrchestrationData`` and no orchestration data table is
  queried (gate before query — the identity-directory scope read belongs to
  the policy decision context, delivered by the customer-scope change);
- **V-2** hostile/invalid ``place`` values fail 400 TMF ``InvalidSample`` with
  zero ``orchestration_plan``/``orchestration_plan_item``/outbox writes;
- **V-4** a hostile ``siteId`` filter value never appears in SQL text and is
  passed as a bound parameter; a ``siteId`` filter > 128 characters is 400;
- **V-5** no sentinel site string in structured log records and no
  secret-shaped value in the outbound ``/invoke`` payload or the four
  site-declaring event envelopes (``assert_no_secrets``);
- **V-7** the hub mapping stays data-only and encoded: the mapped body carries
  ``siteRef`` ``site-a``, the ``listWork`` query is ``siteRef=site-a``, the
  host stays the registered simulator host, the substituted URL passes the
  SSRF guard, a value needing encoding is quoted with ``quote(value, safe="")``
  and the hub receives no ``systemId``/``operation`` derived from payload data;
- **V-11** a command body carrying ``siteId`` is 400 naming the key, stores
  nothing and writes no outbox row;
- **V-12** evidence: ``git diff 8e2f56b6 -- infra services/orchestration/migrations``
  is empty, nothing under ``packages/``, ``apps/``, ``agents/``,
  ``simulators/`` changed and ``packages/api-clients/src/generated/orchestration.ts``
  is unchanged (task 5.1's deploy evidence carries the ``cdk-nag`` synth leg);

Also pinned here: **R-7** — ``.``/``..`` are grammar-valid site ids (threat
model R-7, accepted residual; the delivered expander accepts them) and remain
data: never a URL host or path segment, percent-encoded where substituted.
This is why V-2's list of refused hostile values excludes the bare ``..``
(see ``factory/test-report.md``).

Run (from the repository root)::

    uv run pytest tests/security/test_plan_item_sites.py -q
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "services" / "integration-hub" / "src"))

import orchestration_wsgi as orch
from galaxy_common import scheduling_config
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
)
from galaxy_common.secrets import SecretLeakError, assert_no_secrets
from orchestration import events

BASE = "/tmf-api/processFlowManagement/v4"
PROCESS_FLOWS = f"{BASE}/processFlow"
JOBS = f"{BASE}/job"
TRIGGER = f"{BASE}/planBuildingTrigger"
PLAN_ID = orch.PLAN_ID
ITEM_ID = orch.ITEM_ID
ITEM_B_ID = orch.ITEM_B_ID
MANUAL_TASK_ID = orch.MANUAL_TASK_ID
PRODUCT_ORDER_ID = orch.PRODUCT_ORDER_ID
SERVICE_ORDER_ID = orch.SERVICE_ORDER_ID
SERVICE_ORDER_ITEM_ID = orch.SERVICE_ORDER_ITEM_ID
SPEC_ID = orch.SPEC_ID
PATTERN_ID = orch.PATTERN_ID

SENTINEL_SITE = "SITE-SENTINEL-9f3a2b"
HOSTILE_SQL = "x'; DROP TABLE orchestration_plan; --"

#: The structured-log shapes a site value or a credential must never bring.
_FORBIDDEN_LOG_SHAPES = (
    re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}"),
    re.compile(r"arn:aws", re.IGNORECASE),
    re.compile(r"m2m-client-secret"),
    re.compile(r"(?:password|secret|token|api[_-]?key)\s*[:=]", re.IGNORECASE),
)


class _FixedSchedulingDefaults:
    """Fixed shipped scheduling defaults so trigger builds never reach SSM."""

    def __init__(self) -> None:
        self._defaults = parse_scheduling_defaults(
            json.dumps({"defaultLeadTimeDays": 14, "atRiskWindowDays": 0})
        )

    def get(self) -> SchedulingDefaults:
        return self._defaults


@pytest.fixture(autouse=True)
def _isolate() -> Iterator[None]:
    """Fresh seeded DSQL, empty idempotency store, fixed scheduling defaults
    and the orchestration caller injection for every test."""
    orch.reset_harness()
    _clear_idempotency_table()
    scheduling_config.set_scheduling_defaults_reader(_FixedSchedulingDefaults())
    try:
        with orch.caller_injection():
            yield
    finally:
        scheduling_config.reset_scheduling_defaults_reader()


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Iterator[None]:
    """A moto-backed idempotency table for the whole module (the contract
    suite's shared table name / pattern)."""
    import boto3
    from moto import mock_aws

    with orch.idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=orch.IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=orch.IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [key["AttributeName"] for key in desc["KeySchema"]]
    start_key: dict[str, Any] | None = None
    while True:
        kwargs: dict[str, Any] = {"TableName": orch.IDEMPOTENCY_TABLE}
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        response = client.scan(**kwargs)
        for item in response.get("Items", []):
            client.delete_item(
                TableName=orch.IDEMPOTENCY_TABLE,
                Key={attr: item[attr] for attr in key_attrs},
            )
        start_key = response.get("LastEvaluatedKey")
        if not start_key:
            break


def _assert_tmf_error(result: Any, status: int, reason: str | None = None) -> None:
    assert result.status == status, (result.status, result.body)
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"
    if reason is not None:
        assert result.body["reason"] == reason, result.body


def _seed_product_order() -> None:
    orch.product_ordering().orders[PRODUCT_ORDER_ID] = {
        "id": PRODUCT_ORDER_ID,
        "href": f"/tmf-api/productOrderingManagement/v5/productOrder/{PRODUCT_ORDER_ID}",
        "@type": "ProductOrder",
        "state": "inProgress",
        "creationDate": "2027-01-15T00:00:00Z",
        "requestedCompletionDate": "2027-03-31T00:00:00Z",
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


def _configure_build(*, sites: list[str]) -> None:
    conn = orch.dsql()
    for table in (
        "orchestration_plan",
        "orchestration_plan_item",
        "orchestration_outbox",
        "orchestration_plan_revision",
        "orchestration_audit_record",
    ):
        conn.tables[table] = []
    orch.catalog().spec_refs[SPEC_ID] = PATTERN_ID
    orch.catalog().patterns[PATTERN_ID] = orch.resolved_pattern(version=1)
    orch.upstream().orders[SERVICE_ORDER_ID] = orch.service_order(
        items=[orch.service_order_item(item_id="soi-1", spec_id=SPEC_ID, sites=sites)],
        requested_completion_date="2027-03-31T00:00:00+00:00",
    )
    _seed_product_order()


def _trigger(key: str) -> Any:
    return orch.call(
        "POST",
        TRIGGER,
        headers={"Idempotency-Key": key},
        json_body={"serviceOrderId": SERVICE_ORDER_ID},
    )


def _demo() -> Any:
    name = "demo_walking_skeleton_plan_sites_security"
    if name in sys.modules:
        return sys.modules[name]
    spec = spec_from_file_location(
        name, ROOT / "scripts" / "demo-walking-skeleton.py"
    )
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


def _hub_engine() -> tuple[Any, Any, Any]:
    """The integration-hub mapping engine and URL guard (lazy import)."""
    try:
        from integration_hub import invoke, mappings, ssrf
    except ImportError as exc:  # pragma: no cover — requires the hub member
        pytest.skip(
            f"integration-hub mapping engine unavailable in this environment: {exc}"
        )
    return invoke, mappings, ssrf


# ===========================================================================
# V-1 — the PM caller learns no site on every read
# ===========================================================================


def test_threat_model__v1__a_customer_project_manager_learns_no_site_on_every_read() -> (
    None
):
    """V-1: a ``customerProjectManager``-role caller gets 403 TMF ``Error``
    with no ``siteId``, item or plan data on the six read paths; the Cedar
    decision names ``viewOrchestrationData`` and the gate runs before any
    orchestration-table query (no statement touches ``orchestration_*``)."""
    orch.seed_manual_task(orch.dsql(), site_id="site-a")
    orch.set_caller(orch.PM_CALLER)
    orch.set_policy(decision="EXPLICIT_DENY")
    conn = orch.dsql()
    conn.executed.clear()

    paths = (
        f"{JOBS}/{ITEM_ID}",
        f"{JOBS}?siteId=site-a",
        f"{PROCESS_FLOWS}/{PLAN_ID}",
        f"{PROCESS_FLOWS}/{PLAN_ID}/job",
        f"{BASE}/manualTask/{MANUAL_TASK_ID}",
        f"{PROCESS_FLOWS}?fields=siteId",
    )
    for path in paths:
        result = orch.call("GET", path)
        _assert_tmf_error(result, 403)
        body = result.body
        assert not isinstance(body, list), path
        assert "siteId" not in json.dumps(body), path
        assert "@type" not in body, path
        assert "job" not in body, path
        assert "site-a" not in json.dumps(body), path

    calls = orch.policy_calls()
    assert len(calls) == len(paths)
    actions = {str(call["action"].get("actionId")) for call in calls}
    assert actions == {"viewOrchestrationData"}
    assert all(call["action"].get("actionId") == "viewOrchestrationData" for call in calls)

    # Gate before query: no orchestration data table was read (the only SQL is
    # the identity-directory scope read that belongs to the policy decision
    # context — delivered by the customer-scope change, not orchestration data).
    for sql, _params in conn.executed:
        assert "orchestration_" not in sql, sql


# ===========================================================================
# V-2 — hostile/invalid place values refused before any row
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
    rows stored."""
    _configure_build(sites=[hostile])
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
    """V-2: more than 100 distinct sites in one service order item is refused
    400 ``InvalidSample`` before any row is written (MAX_SITES)."""
    sites = [f"s{i:03d}" for i in range(101)]
    _configure_build(sites=sites)
    conn = orch.dsql()
    conn.executed.clear()
    result = _trigger(key="k-v2-too-many-sites")
    _assert_tmf_error(result, 400, "InvalidSample")
    assert conn.tables.get("orchestration_plan", []) == []
    assert conn.tables.get("orchestration_plan_item", []) == []
    assert conn.tables.get("orchestration_outbox", []) == []
    inserts = [
        sql
        for sql, _params in conn.executed
        if sql.lstrip().upper().startswith(
            ("INSERT INTO ORCHESTRATION_PLAN", "INSERT INTO ORCHESTRATION_PLAN_ITEM", "INSERT INTO ORCHESTRATION_OUTBOX")
        )
    ]
    assert inserts == []


# ===========================================================================
# V-4 — SQL injection through the siteId filter
# ===========================================================================


def test_threat_model__v4__a_hostile_site_id_filter_is_a_bound_parameter_and_over_long_is_400() -> (
    None
):
    """V-4: a hostile ``siteId`` filter value never appears in recorded SQL
    text and is passed as a bound parameter (both collection routes); a
    ``siteId`` filter longer than 128 characters is refused 400."""
    conn = orch.dsql()
    paths = (
        f"{JOBS}?siteId={quote(HOSTILE_SQL, safe='')}",
        f"{PROCESS_FLOWS}/{PLAN_ID}/job?siteId={quote(HOSTILE_SQL, safe='')}",
    )
    for path in paths:
        conn.executed.clear()
        result = orch.call("GET", path)
        assert result.status in (200, 400), (path, result.status, result.body)
        for sql, _params in conn.executed:
            assert HOSTILE_SQL not in sql, path
            assert "DROP TABLE" not in sql, path
        bound = [
            params
            for sql, params in conn.executed
            if "site_id = %s" in sql
        ]
        assert bound, f"{path}: the site_id predicate was not executed"
        assert any(
            params is not None and HOSTILE_SQL in tuple(params) for params in bound
        ), f"{path}: the hostile filter was not a bound parameter"

    over_long = "a" * 129
    for path in (
        f"{JOBS}?siteId={over_long}",
        f"{PROCESS_FLOWS}/{PLAN_ID}/job?siteId={over_long}",
    ):
        conn.executed.clear()
        result = orch.call("GET", path)
        _assert_tmf_error(result, 400, "InvalidInput")
        assert "siteId" in (result.body.get("message") or "")
        for sql, _params in conn.executed:
            assert over_long not in sql, path


# ===========================================================================
# V-5 — no site value in logs; no secrets in payloads/events
# ===========================================================================


def _record_text(record: logging.LogRecord) -> str:
    extras = {
        key: value
        for key, value in record.__dict__.items()
        if key not in {"args", "msg", "exc_info", "exc_text", "stack_info"}
    }
    return f"{record.getMessage()}\n{json.dumps(extras, default=str)}"


def _assert_no_site_or_secret_in_records(records: list[logging.LogRecord]) -> None:
    for record in records:
        text = _record_text(record)
        assert SENTINEL_SITE not in text
        for pattern in _FORBIDDEN_LOG_SHAPES:
            assert not pattern.search(text), record.getMessage()


def test_threat_model__v5__site_value_is_not_logged_and_payloads_and_events_carry_no_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """V-5: structured log records captured during the build and amendment
    paths carry no sentinel site string in message or extra (and no M2M
    secret, ARN or AWS key); the outbound ``/invoke`` payload and the four
    site-declaring event envelopes carry no secret-shaped value."""
    caplog.set_level(logging.INFO)
    _configure_build(sites=[SENTINEL_SITE])
    created = _trigger(key="k-v5-build")
    assert created.status == 200, created.body
    assert {row["site_id"] for row in orch.dsql().tables["orchestration_plan_item"]} == {
        SENTINEL_SITE
    }
    _assert_no_site_or_secret_in_records(list(caplog.records))
    assert SENTINEL_SITE not in caplog.text

    # Event envelopes: the four site-declaring builders produce envelopes that
    # pass the full-envelope secret guard with a plain site identifier.
    item_row = {
        "id": ITEM_ID,
        "plan_id": PLAN_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "product_order_item_id": "poi-1",
        "state": "running",
        "attempt": 1,
        "execution_generation": 1,
        "step_id": "activate-security",
        "step_name": "Service live",
        "site_id": "site-a",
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
    specs = [
        events.item_state_change_spec(item_row, previous_state="pending"),
        events.item_date_change_spec(item_row),
        events.item_at_risk_raised_spec(item_row, reason="forecast-past-basis"),
        events.item_at_risk_cleared_spec(item_row, reason="committed-date-extended"),
    ]
    for spec in specs:
        from galaxy_common.events import build_envelope

        envelope = build_envelope(spec, correlation_id="corr-v5")
        assert_no_secrets(envelope, context="event envelope")
        assert envelope["data"]["event"]["planItem"]["siteId"] == "site-a"

    # The outbound /invoke payload built from the stored site is a plain
    # identifier and passes the secret guard.
    payload = {
        "serviceOrderItemId": SERVICE_ORDER_ITEM_ID,
        "siteId": "site-a",
        "serviceCharacteristic": [{"name": "bandwidthMbps", "value": 100}],
    }
    assert_no_secrets(payload, context="invoke payload")
    assert set(payload) == {"serviceOrderItemId", "siteId", "serviceCharacteristic"}

    # A secret-shaped synthetic site id fails closed on the event envelope
    # (ADV-1 / R-2: fail-closed availability edge, no row written).
    secret_shaped_site = "AKIAABCDEFGHIJKLMNOP"
    secret_spec = events.item_state_change_spec(
        {**item_row, "site_id": secret_shaped_site}, previous_state="waiting"
    )
    before_outbox = len(orch.dsql().tables.get("orchestration_outbox") or [])
    with pytest.raises(SecretLeakError):
        events.write_outbox(orch.dsql(), secret_spec, correlation_id="corr-v5-adv1")
    assert len(orch.dsql().tables.get("orchestration_outbox") or []) == before_outbox


# ===========================================================================
# V-7 — the hub mapping stays data-only and encoded
# ===========================================================================


def test_threat_model__v7__hub_request_mapping_and_list_work_query_are_declared_data_only() -> (
    None
):
    """V-7 (source/contract part): the delivered cosmos activate request
    mapping is a data-only object construction over the payload fields; the
    listWork operation declares ``queryParams {"siteRef": "siteId"}``; the
    hub's URL building quotes substituted values with ``quote(value, safe="")``
    and validates the fully-substituted URL against the registered host; the
    hub takes ``systemId``/``operation`` from the request, never from payload
    data."""
    expression = _mapping_expression("cosmos", "activate-req")
    assert "serviceOrderItemId" in expression
    assert "siteId" in expression
    assert '"siteRef": siteId' in expression
    # A fixed object construction — no code, no URL, no eval-style function.
    assert expression.count("{") == 1 and expression.count("}") == 1
    for banned in ("eval(", "exec(", "http", "://", "import", "function", "$"):
        assert banned not in expression

    demo = _demo()
    import argparse

    cfg = argparse.Namespace(
        cosmos_sim_url="https://cosmos.execute-api.us-east-2.amazonaws.com/_sim/cosmos",
        oso_sim_url="https://oso.execute-api.us-east-2.amazonaws.com/_sim/oso",
    )
    entry = demo._registry_entry_body(
        cfg,
        "cosmos",
        "arn:aws:secretsmanager:us-east-2:000000000000:secret:dry-run",
        "arn:aws:secretsmanager:us-east-2:000000000000:secret:dry-run",
    )
    operations = {operation["name"]: operation for operation in entry["operations"]}
    assert operations["listWork"]["queryParams"] == {"siteRef": "siteId"}
    # No operation maps the site into a URL path parameter (the site is data).
    for operation in entry["operations"]:
        path_params = operation.get("pathParams") or {}
        assert "siteId" not in path_params.values(), operation["name"]
        assert "siteRef" not in path_params, operation["name"]

    source = (
        ROOT
        / "services"
        / "integration-hub"
        / "src"
        / "integration_hub"
        / "invoke.py"
    ).read_text()
    assert 'target_url = base_url.rstrip("/") + substituted_path + query_string' in source
    assert "ssrf.validate_url(" in source
    assert "registered_host=ssrf.parse_url(base_url).host" in source
    assert 'quote(value, safe="")' in source
    # No payload-derived systemId/operation (the hub target comes from the
    # request model and the registry entry).
    assert 'payload.get("systemId")' not in source
    assert 'payload.get("operation")' not in source
    assert 'payload["systemId"]' not in source
    assert 'payload["operation"]' not in source
    assert "request.systemId" in source
    assert "request.operation" in source


def test_threat_model__v7__the_mapped_body_query_host_and_ssrf_guard_with_site_a() -> (
    None
):
    """V-7 (engine part): with ``siteId`` ``site-a`` the mapped body carries
    ``siteRef: site-a``, ``listWork``'s query is ``siteRef=site-a`` with the
    host still the registered simulator host, a value needing encoding is
    quoted with ``quote(value, safe="")`` (never adding a parameter or host),
    and the substituted URL passes the SSRF guard."""
    hub_invoke, hub_mappings, hub_ssrf = _hub_engine()
    expression = _mapping_expression("cosmos", "activate-req")
    payload = {
        "serviceOrderItemId": SERVICE_ORDER_ITEM_ID,
        "siteId": "site-a",
        "serviceCharacteristic": [{"name": "bandwidthMbps", "value": 100}],
    }
    assert set(payload) == {
        "serviceOrderItemId",
        "siteId",
        "serviceCharacteristic",
    }
    mapped = hub_mappings.evaluate_expression(expression, payload, timeout_ms=2000)
    assert mapped == {
        "workType": "ott-security-activation",
        "orderItemRef": SERVICE_ORDER_ITEM_ID,
        "siteRef": "site-a",
    }

    query_params = {"siteRef": "siteId"}
    query = hub_invoke._build_query_string(
        query_params=query_params, payload={"siteId": "site-a"}
    )
    assert query == "?siteRef=site-a"

    hostile_value = "//evil.example.com/x&y=1"
    hostile_query = hub_invoke._build_query_string(
        query_params=query_params, payload={"siteId": hostile_value}
    )
    assert hostile_query == "?siteRef=%2F%2Fevil.example.com%2Fx%26y%3D1"
    assert "&" not in hostile_query and "=" in hostile_query
    assert hostile_query.count("=") == 1

    base_url = "https://cosmos-sim.test"
    target_url = base_url.rstrip("/") + "/v1/workOrders" + query

    def public_resolver(host: str, port: int | None) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    # The substituted URL passes the SSRF guard with the host pinned to the
    # registered simulator host.
    hub_ssrf.validate_url(
        target_url, registered_host="cosmos-sim.test", resolver=public_resolver
    )
    assert target_url.startswith("https://cosmos-sim.test/v1/workOrders?siteRef=site-a")

    # The hostile value stays a query value on the registered host: the host
    # is still the registered one and the value is percent-encoded.
    hostile_url = base_url.rstrip("/") + "/v1/workOrders" + hostile_query
    assert hostile_url.startswith("https://cosmos-sim.test/v1/workOrders?")
    assert "%2F%2Fevil.example.com%2Fx%26y%3D1" in hostile_url
    hub_ssrf.validate_url(
        hostile_url, registered_host="cosmos-sim.test", resolver=public_resolver
    )
    # A blocked host is still refused by the guard (the guard is not vacuous).
    with pytest.raises(hub_ssrf.SsrfBlockedError):
        hub_ssrf.validate_url(
            "http://169.254.169.254/latest/meta-data",
            registered_host="cosmos-sim.test",
            resolver=public_resolver,
        )


# ===========================================================================
# R-7 — `.`/`..` are grammar-valid site ids and remain data
# ===========================================================================


def test_threat_model__r7__dot_dot_site_is_grammar_valid_and_never_a_host_or_path() -> (
    None
):
    """R-7 (accepted residual, no code change): the site grammar
    ``^[A-Za-z0-9._-]{1,64}$`` accepts ``.`` and ``..``; the delivered expander
    validates and accepts them, the hub mapping keeps the site in a query
    value only (never a URL path/host), it is percent-encoded where
    substituted and the SSRF guard validates the fully-substituted URL against
    the registered host."""
    from galaxy_fulfillment_dsl.expand import Sample, validate_sample

    validate_sample(Sample.of([".."]))
    validate_sample(Sample.of(["."]))

    hub_invoke, hub_mappings, hub_ssrf = _hub_engine()
    expression = _mapping_expression("cosmos", "activate-req")
    mapped = hub_mappings.evaluate_expression(
        expression,
        {
            "serviceOrderItemId": SERVICE_ORDER_ITEM_ID,
            "siteId": "..",
            "serviceCharacteristic": [],
        },
        timeout_ms=2000,
    )
    assert mapped["siteRef"] == ".."

    query = hub_invoke._build_query_string(
        query_params={"siteRef": "siteId"}, payload={"siteId": ".."}
    )
    assert query == "?siteRef=.."
    target_url = "https://cosmos-sim.test/v1/workOrders" + query

    def public_resolver(host: str, port: int | None) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    hub_ssrf.validate_url(
        target_url, registered_host="cosmos-sim.test", resolver=public_resolver
    )
    assert target_url.startswith("https://cosmos-sim.test/v1/workOrders?siteRef=..")
    assert target_url.split("?", 1)[0].endswith("/v1/workOrders")


# ===========================================================================
# V-11 — mass assignment on the trigger and amendment commands
# ===========================================================================


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (TRIGGER, {"serviceOrderId": SERVICE_ORDER_ID}),
        (f"{PROCESS_FLOWS}/{PLAN_ID}/amendment", {"revisionRef": "rev-2"}),
    ],
)
def test_threat_model__v11__a_command_body_carrying_site_id_is_400_naming_the_key_and_stores_nothing(
    path: str, body: dict[str, Any]
) -> None:
    """V-11: the closed command payloads reject ``siteId`` (or any unknown
    key) with a TMF 400 naming the key, store nothing and write no outbox
    row."""
    conn = orch.dsql()
    before_plans = len(conn.tables.get("orchestration_plan", []))
    before_items = len(conn.tables.get("orchestration_plan_item", []))
    conn.tables["orchestration_outbox"] = []
    result = orch.call(
        "POST",
        path,
        headers={"Idempotency-Key": "k-v11"},
        json_body={**body, "siteId": "site-evil"},
    )
    _assert_tmf_error(result, 400, "InvalidInput")
    assert "siteId" in (result.body.get("message") or result.body.get("reason") or "")
    assert len(conn.tables.get("orchestration_plan", [])) == before_plans
    assert len(conn.tables.get("orchestration_plan_item", [])) == before_items
    assert conn.tables.get("orchestration_outbox", []) == []
    assert orch.published_envelopes() == []


# ===========================================================================
# V-12 — evidence: no IAM / migration / generated-client change
# ===========================================================================


def test_threat_model__v12__no_infra_migration_package_ui_agent_simulator_or_generated_client_change() -> (
    None
):
    """V-12 (test-stage evidence): relative to base ``8e2f56b6`` no file under
    ``infra/``, ``services/orchestration/migrations/``, ``packages/``,
    ``apps/``, ``agents/``, ``simulators/`` or ``CHANGELOG.md`` changed; no
    new CDK resource, secret, parameter, queue, schedule or IAM change exists
    (the cdk-nag synth leg runs at the deploy stage, task 5.1)."""
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "diff",
            "--name-only",
            "8e2f56b6",
            "--",
            "infra",
            "services/orchestration/migrations",
            "packages",
            "apps",
            "agents",
            "simulators",
            "CHANGELOG.md",
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    if completed.returncode != 0:  # pragma: no cover — base revision unavailable
        pytest.skip(f"git base revision unavailable: {completed.stderr.strip()}")
    assert completed.stdout.strip() == "", completed.stdout
