"""Unit tests for the TMF701 read surface (task 4.2).

Covers the spec scenarios: "Read plan by id returns the graph", "Collection
retrieval is paginated with totals", "Collection is filterable by order",
"Unknown id returns 404", "Plan graph is served from the projection" (the
no-durable-execution-APIs proof) — plus the ``fields=``/filter injection
legs (never reaching the SQL text, TM-ORCH-09), the paging/enum validation
400s and the auth gates (401/403/503 — the Cedar gate runs before any query).
"""

from __future__ import annotations

import ast
import json
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from galaxy_common import scheduling_config
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
)
from galaxy_common.testing import make_api_event
from orchestration import manual_tasks, plan_builder, reads, repository

from .conftest import (
    ITEM_ID,
    PATTERN_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    SERVICE_ORDER_ITEM_ID,
    SPEC_ID,
    resolved_pattern,
    seed_fallout_task,
    seed_item,
    seed_order_status,
    seed_plan,
    service_order,
    service_order_item,
)
from .principals import ORDER_OPERATIONS, PM

BASE = "/tmf-api/processFlowManagement/v4"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


@pytest.fixture(autouse=True)
def _authorized(as_caller: Any, vp: Any) -> None:
    """Every read test runs as an authorized order-operations caller unless
    the test stages its own caller."""
    as_caller(ORDER_OPERATIONS)


# --------------------------------------------------------------------------
# add-four-date-model (task 3.5) test helpers
# --------------------------------------------------------------------------


class _FixedSchedulingDefaults:
    """A scheduling-defaults provider with a fixed live at-risk window."""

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
def _scheduling_defaults() -> Any:
    """Inject a deterministic scheduling-defaults reader (window 0, the
    shipped default) so reads never reach SSM and never depend on the ambient
    configuration."""
    reader = _FixedSchedulingDefaults()
    scheduling_config.set_scheduling_defaults_reader(reader)
    yield reader
    scheduling_config.reset_scheduling_defaults_reader()


def _freeze_now(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    monkeypatch.setattr(reads, "_now", lambda: instant, raising=False)


def _seed_plan_with_snapshot(
    dsql: Any,
    *,
    plan_id: str = PLAN_ID,
    state: str = "active",
    acceptance_date: str | None = "2027-01-15T00:00:00+00:00",
    lead_time_days: int | None = 14,
    **kwargs: Any,
) -> None:
    seed_plan(dsql, plan_id=plan_id, state=state, **kwargs)
    row = next(
        entry for entry in dsql.tables["orchestration_plan"] if entry["id"] == plan_id
    )
    row["acceptance_date"] = acceptance_date
    row["lead_time_days"] = lead_time_days


def _seed_dated_item(dsql: Any, **kwargs: Any) -> None:
    """Seed a plan item carrying the four dates, product order item id and the
    persisted derived/jeopardy columns (task 3.5)."""
    item_id = kwargs.pop("item_id", ITEM_ID)
    state = kwargs.pop("state", "running")
    requested_date = kwargs.pop("requested_date", "2027-03-31T00:00:00+00:00")
    committed_date = kwargs.pop("committed_date", "2027-02-20T00:00:00+00:00")
    forecast_date = kwargs.pop("forecast_date", "2027-02-25T00:00:00+00:00")
    actual_date = kwargs.pop("actual_date", None)
    product_order_item_id = kwargs.pop("product_order_item_id", "1")
    derived_status = kwargs.pop("derived_status", "atRisk")
    at_risk = kwargs.pop("at_risk", True)
    overdue = kwargs.pop("overdue", False)
    step_timer_jeopardy = kwargs.pop("step_timer_jeopardy", False)
    slippage_jeopardy = kwargs.pop("slippage_jeopardy", True)
    hold_jeopardy = kwargs.pop("hold_jeopardy", False)
    fallout_jeopardy = kwargs.pop("fallout_jeopardy", False)
    jeopardy = kwargs.pop("jeopardy", True)
    seed_item(
        dsql,
        item_id=item_id,
        state=state,
        due_date=requested_date,
        **kwargs,
    )
    row = next(
        entry
        for entry in dsql.tables["orchestration_plan_item"]
        if entry["id"] == item_id
    )
    row.update(
        {
            "product_order_item_id": product_order_item_id,
            "requested_date": requested_date,
            "committed_date": committed_date,
            "forecast_date": forecast_date,
            "actual_date": actual_date,
            "derived_status": derived_status,
            "at_risk": at_risk,
            "overdue": overdue,
            "step_timer_jeopardy": step_timer_jeopardy,
            "slippage_jeopardy": slippage_jeopardy,
            "hold_jeopardy": hold_jeopardy,
            "fallout_jeopardy": fallout_jeopardy,
            "jeopardy": jeopardy,
        }
    )


# ==========================================================================
# Read plan by id returns the graph
# ==========================================================================


def test_retrieve_plan_by_id_returns_the_graph(dsql: Any) -> None:
    """Spec scenario "Read plan by id returns the graph": the response
    carries the items with their dependencies, states, pattern version and
    PONR positions, with non-empty ``id``, ``href`` and ``@type``."""
    seed_plan(dsql)
    seed_item(
        dsql, item_id="11111111-0000-4000-8000-000000000001", step_id="a", depends_on=[]
    )
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        step_id="b",
        depends_on=["11111111-0000-4000-8000-000000000001"],
        ponr=True,
        state="waiting",
        jeopardy=True,
        step_name="Service live",
    )
    seed_item(
        dsql,
        item_id="33333333-0000-4000-8000-000000000003",
        step_id="c",
        depends_on=["22222222-0000-4000-8000-000000000002"],
        state="pending",
    )

    result = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == PLAN_ID
    assert body["href"] == f"{BASE}/processFlow/{PLAN_ID}"
    assert body["@type"] == "ProcessFlow"
    assert body["state"] == "active"
    assert body["serviceOrderId"] == "b1c2d3e4-0000-4000-8000-000000000001"
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["generation"] == 1

    jobs = body["job"]
    assert len(jobs) == 3
    by_step = {job["stepId"]: job for job in jobs}
    assert by_step["a"]["dependsOn"] == []
    assert by_step["b"]["dependsOn"] == ["11111111-0000-4000-8000-000000000001"]
    assert by_step["b"]["state"] == "waiting"
    assert by_step["b"]["ponr"] is True
    assert by_step["b"]["jeopardy"] is True
    assert by_step["b"]["stepName"] == "Service live"
    assert by_step["c"]["dependsOn"] == ["22222222-0000-4000-8000-000000000002"]
    for job in jobs:
        assert job["id"]
        assert job["href"]
        assert job["@type"] == "Job"
        assert job["patternVersion"] == 1
        assert job["processFlowId"] == PLAN_ID


# ==========================================================================
# Collection retrieval is paginated with totals
# ==========================================================================


def test_collection_retrieval_is_paginated_with_totals(dsql: Any) -> None:
    """Spec scenario: 12 plans exist; ``offset=0&limit=10`` returns at most
    10 items with consistent ``X-Total-Count``/``X-Result-Count`` headers."""
    for index in range(12):
        seed_plan(
            dsql,
            plan_id=f"f1e2d3c4-0000-4000-8000-0000000000{index:02d}",
            service_order_id=f"b1c2d3e4-0000-4000-8000-0000000000{index:02d}",
            product_order_id=f"a1b2c3d4-0000-4000-8000-0000000000{index:02d}",
        )
    result = reads.list_process_flow_handler(
        make_api_event(
            method="GET", path=f"{BASE}/processFlow", query_string="offset=0&limit=10"
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 10
    headers = {key.lower(): value for key, value in result["headers"].items()}
    assert headers["x-total-count"] == "12"
    assert headers["x-result-count"] == "10"

    # The second page returns the remainder.
    result2 = reads.list_process_flow_handler(
        make_api_event(
            method="GET", path=f"{BASE}/processFlow", query_string="offset=10&limit=10"
        ),
        None,
    )
    assert len(_body(result2)) == 2
    headers2 = {key.lower(): value for key, value in result2["headers"].items()}
    assert headers2["x-total-count"] == "12"
    assert headers2["x-result-count"] == "2"


# ==========================================================================
# Collection is filterable by order
# ==========================================================================


def test_collection_is_filterable_by_order(dsql: Any) -> None:
    """Spec scenario: plans exist for po-1 and po-2; filtering by po-1
    returns only po-1's plans."""
    seed_plan(dsql, plan_id=PLAN_ID)
    seed_plan(
        dsql,
        plan_id="f1e2d3c4-0000-4000-8000-000000000002",
        service_order_id="b1c2d3e4-0000-4000-8000-000000000002",
        product_order_id="a1b2c3d4-0000-4000-8000-000000000002",
    )
    result = reads.list_process_flow_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow",
            query_string=f"orderId={PRODUCT_ORDER_ID}",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["productOrderId"] == PRODUCT_ORDER_ID

    # The state filter works too (and an out-of-enum value is a 400).
    seed_plan(dsql, plan_id="f1e2d3c4-0000-4000-8000-000000000003", state="hold")
    held = reads.list_process_flow_handler(
        make_api_event(
            method="GET", path=f"{BASE}/processFlow", query_string="state=hold"
        ),
        None,
    )
    assert len(_body(held)) == 1
    invalid = reads.list_process_flow_handler(
        make_api_event(
            method="GET", path=f"{BASE}/processFlow", query_string="state=bogus"
        ),
        None,
    )
    assert invalid["statusCode"] == 400


# ==========================================================================
# Unknown id returns 404
# ==========================================================================


@pytest.mark.parametrize(
    ("handler", "path"),
    [
        (
            reads.retrieve_process_flow_handler,
            f"{BASE}/processFlow/00000000-0000-4000-8000-0000000000ff",
        ),
        (
            reads.retrieve_job_handler,
            f"{BASE}/job/00000000-0000-4000-8000-0000000000ff",
        ),
        (
            reads.retrieve_fallout_task_handler,
            f"{BASE}/falloutTask/00000000-0000-4000-8000-0000000000ff",
        ),
    ],
)
def test_unknown_id_returns_404(handler: Any, path: str, dsql: Any) -> None:
    """Spec scenario: an unknown id returns a TMF-shaped 404 whose ``code``
    and ``reason`` are non-empty (and the message names the id)."""
    result = handler(make_api_event(method="GET", path=path), None)
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert body["code"]
    assert body["reason"]


def test_malformed_uuid_id_is_404(dsql: Any) -> None:
    """A malformed ``{id}`` is a 404 (no such resource) — never a 500."""
    result = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/not-a-uuid"), None
    )
    assert result["statusCode"] == 404


def test_unknown_plan_id_on_the_subresource_is_404(dsql: Any) -> None:
    """``GET /processFlow/{id}/job`` for an unknown plan is a 404."""
    result = reads.list_process_flow_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow/00000000-0000-4000-8000-0000000000ff/job",
        ),
        None,
    )
    assert result["statusCode"] == 404


# ==========================================================================
# Plan graph is served from the projection (no durable-execution APIs)
# ==========================================================================

_FORBIDDEN_READ_SURFACE_TOKENS = (
    "boto3",
    "lambda",
    "invoke",
    "durable",
    "SendDurableExecutionCallback",
    "DescribeExecution",
    "GetDurableExecution",
    "aws_durable_execution_sdk",
)


def test_reads_module_never_references_durable_execution_apis() -> None:
    """Spec scenario "Plan graph is served from the projection" (D10): an
    AST scan of ``reads.py`` proves no code path references a durable-
    execution or Lambda API — the plan tables ARE the projections."""
    source = Path(reads.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    referenced: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            referenced.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                referenced.add(node.module)
        elif isinstance(node, ast.Attribute):
            referenced.add(node.attr)
        elif isinstance(node, ast.Name):
            referenced.add(node.id)
    joined = " ".join(sorted(referenced))
    for token in _FORBIDDEN_READ_SURFACE_TOKENS:
        assert token not in joined, f"reads.py references '{token}' (D10 violation)"


def test_reads_run_with_only_the_dsql_seam(dsql: Any) -> None:
    """The read handlers complete with ONLY the DSQL provider wired — no
    Lambda, publisher, upstream or catalog seam exists on the read path
    (a durable-execution query would need one)."""
    from orchestration import deps

    seed_plan(dsql)
    seed_item(dsql)
    # No other seam is set (the autouse reset guarantees it); the read must
    # not touch one.
    assert deps._lambda_client is None
    assert deps._publisher is None
    assert deps._upstream_client is None
    assert deps._catalog_client is None
    result = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}"), None
    )
    assert result["statusCode"] == 200
    assert len(_body(result)["job"]) == 1
    assert deps._lambda_client is None


# ==========================================================================
# fields= / filter injection never reaches the SQL text (TM-ORCH-09)
# ==========================================================================


def test_fields_and_filter_values_never_reach_sql_text(dsql: Any) -> None:
    """Injection attempts through ``fields=``, the filters and the paging
    params are bound parameters or post-query projections — the executed SQL
    text never carries a caller value."""
    seed_plan(dsql)
    seed_item(dsql)
    injection = "po-1' OR '1'='1"
    result = reads.list_process_flow_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow",
            query_string=f"orderId={injection}&fields=id%3B--&limit=10",
        ),
        None,
    )
    # The over-long/unknown fields attribute is a 400; the filter value is
    # bound (matches nothing) — either way no caller value is in the SQL.
    assert result["statusCode"] in (200, 400)
    for sql, _params in dsql.executed:
        assert injection not in sql
        assert "OR '1'='1" not in sql


def test_filter_injection_as_a_valid_length_value_is_bound(dsql: Any) -> None:
    """A within-bound injection-shaped filter value is a bound parameter:
    the query executes, matches nothing, and the SQL text is untouched."""
    seed_plan(dsql)
    injection = "x' UNION SELECT * FROM orchestration_plan --"
    assert len(injection) <= 128
    result = reads.list_process_flow_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow",
            query_string=f"orderId={injection}",
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result) == []
    # No caller value is ever spliced into SQL text: the injection string
    # appears in no executed statement.
    for sql, _params in dsql.executed:
        assert injection not in sql
    # The value reached the plan-collection statements as a bound parameter
    # (never in the SQL text), and those statements are UNION-free — the
    # filter cannot alter their shape.
    plan_statements = [
        (sql, params)
        for sql, params in dsql.executed
        if "orchestration_plan" in sql and params
    ]
    assert plan_statements
    for sql, params in plan_statements:
        assert "UNION" not in sql
        assert any(injection == str(param) for param in params)
    # The read path's only UNION-bearing statement is the fixed
    # identity-directory scope query the Cedar gate runs (effective customer
    # coverage, galaxy_common.directory). It is not caller-controlled, carries
    # none of the filter's value, and is the sole statement allowed to contain
    # UNION ALL.
    for sql, params in dsql.executed:
        if "UNION" in sql:
            assert "identity_customer_assignment" in sql
            assert "identity_user_group_member" in sql
            assert "UNION ALL" in sql
            assert injection not in [str(param) for param in params]


def test_unknown_fields_attribute_is_400(dsql: Any) -> None:
    seed_plan(dsql)
    result = reads.list_process_flow_handler(
        make_api_event(
            method="GET", path=f"{BASE}/processFlow", query_string="fields=bogusAttr"
        ),
        None,
    )
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "InvalidInput"
    assert "bogusAttr" in body["message"]


def test_fields_selection_keeps_the_required_attributes(dsql: Any) -> None:
    """The m-0900 lesson: ``fields=`` selection never strips the schema's
    ``required`` attributes (the projection cannot produce a
    schema-violating body)."""
    seed_plan(dsql)
    seed_item(dsql)
    result = reads.retrieve_process_flow_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow/{PLAN_ID}",
            query_string="fields=generation",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    # Required: id, href, @type, state — plus the selected generation.
    assert set(body) == {"id", "href", "@type", "state", "generation"}


def test_paging_validation(dsql: Any) -> None:
    """limit > 100 / limit < 1 / offset < 0 / non-integer are 400s (no
    silent clamping); an empty value is a schema violation."""
    seed_plan(dsql)
    for query in (
        "limit=101",
        "limit=0",
        "offset=-1",
        "limit=abc",
        "limit=",
        "offset=",
    ):
        result = reads.list_process_flow_handler(
            make_api_event(
                method="GET", path=f"{BASE}/processFlow", query_string=query
            ),
            None,
        )
        assert result["statusCode"] == 400, query


# ==========================================================================
# The remaining read resources (job, falloutTask, orderStatus)
# ==========================================================================


def test_list_jobs_across_plans(dsql: Any) -> None:
    seed_plan(dsql)
    seed_item(dsql, item_id="11111111-0000-4000-8000-000000000001", site_id="site-a")
    seed_item(
        dsql,
        item_id="22222222-0000-4000-8000-000000000002",
        site_id="site-b",
        state="completed",
    )
    result = reads.list_job_handler(
        make_api_event(
            method="GET", path=f"{BASE}/job", query_string=f"orderId={PRODUCT_ORDER_ID}"
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert len(_body(result)) == 2

    by_site = reads.list_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job", query_string="siteId=site-a"),
        None,
    )
    body = _body(by_site)
    assert len(body) == 1
    assert body[0]["siteId"] == "site-a"

    # A malformed planId filter is a 400 (contract: format uuid).
    bad = reads.list_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job", query_string="planId=nope"),
        None,
    )
    assert bad["statusCode"] == 400


def test_retrieve_job(dsql: Any) -> None:
    seed_plan(dsql)
    seed_item(dsql, state="fallout", last_error="poll timeout", callback_id="cb-1")
    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["state"] == "fallout"
    assert body["lastError"] == "poll timeout"
    assert body["attempt"] == 1


def test_fallout_task_reads(dsql: Any) -> None:
    seed_plan(dsql)
    seed_item(dsql, state="fallout")
    seed_fallout_task(dsql)
    listed = reads.list_fallout_task_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/falloutTask",
            query_string=f"orderId={PRODUCT_ORDER_ID}&state=open",
        ),
        None,
    )
    assert listed["statusCode"] == 200
    body = _body(listed)
    assert len(body) == 1
    assert body[0]["state"] == "open"
    assert body[0]["failureReason"] == "polling exhausted"
    assert body[0]["attempts"] == 3

    retrieved = reads.retrieve_fallout_task_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/falloutTask/c3d4e5f6-0000-4000-8000-00000000000d",
        ),
        None,
    )
    assert retrieved["statusCode"] == 200

    invalid_state = reads.list_fallout_task_handler(
        make_api_event(
            method="GET", path=f"{BASE}/falloutTask", query_string="state=unknown"
        ),
        None,
    )
    assert invalid_state["statusCode"] == 400


def test_retrieve_order_status(dsql: Any) -> None:
    """Spec scenario "Status reflects events, not execution queries": the
    roll-up projection is served from the ``orchestration_order_status``
    row."""
    seed_order_status(dsql, jeopardy=True)
    result = reads.retrieve_order_status_handler(
        make_api_event(method="GET", path=f"{BASE}/orderStatus/{PRODUCT_ORDER_ID}"),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["planId"] == PLAN_ID
    assert body["state"] == "active"
    assert body["jeopardy"] is True
    assert body["itemsTotal"] == 3
    assert body["lastSignal"] == "firstActivity"

    missing = reads.retrieve_order_status_handler(
        make_api_event(method="GET", path=f"{BASE}/orderStatus/no-such-order"), None
    )
    assert missing["statusCode"] == 404


# ==========================================================================
# The read gate (D14, m-1129 / TM-ORCH-01) — the full auth legs are proven
# in test_router.py; here the gate is pinned per read resource.
# ==========================================================================


@pytest.mark.parametrize(
    ("handler", "path"),
    [
        (reads.list_process_flow_handler, f"{BASE}/processFlow"),
        (reads.retrieve_process_flow_handler, f"{BASE}/processFlow/{PLAN_ID}"),
        (
            reads.list_process_flow_job_handler,
            f"{BASE}/processFlow/{PLAN_ID}/job",
        ),
        (reads.list_job_handler, f"{BASE}/job"),
        (reads.retrieve_job_handler, f"{BASE}/job/{ITEM_ID}"),
        (reads.list_fallout_task_handler, f"{BASE}/falloutTask"),
        (
            reads.retrieve_fallout_task_handler,
            f"{BASE}/falloutTask/c3d4e5f6-0000-4000-8000-00000000000d",
        ),
        (reads.retrieve_order_status_handler, f"{BASE}/orderStatus/{PRODUCT_ORDER_ID}"),
    ],
)
def test_customer_project_manager_is_denied_every_read(
    handler: Any, path: str, as_caller: Any, vp: Any, dsql: Any
) -> None:
    """Spec scenario "Caller without read authorization cannot read": a
    customerProjectManager-role caller gets 403 TMF-shaped on EVERY read
    (the Cedar deny) and no plan, item, projection or fallout data is
    returned."""
    seed_plan(dsql)
    seed_item(dsql)
    seed_fallout_task(dsql)
    seed_order_status(dsql)
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    result = handler(make_api_event(method="GET", path=path), None)
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"


def test_vp_unavailable_fails_closed_503(as_caller: Any, vp: Any, dsql: Any) -> None:
    """VP outage → 503 ServiceUnavailable, never access (fail closed)."""
    seed_plan(dsql)
    vp.raises = TimeoutError("vp timeout")
    as_caller(ORDER_OPERATIONS)
    result = reads.list_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow"), None
    )
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["code"] == "503"
    # The delivered fail-closed reason (py-common policy.authorize): the
    # TMF Error schema requires only a non-empty reason.
    assert body["reason"] == "PolicyServiceUnavailable"


# ==========================================================================
# add-four-date-model (task 3.5): plan reads expose the four dates, SLA
# basis + source, derived status, at-risk/overdue and jeopardy sources
# ==========================================================================


def test_job_read_exposes_four_dates_sla_basis_and_derived_status(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "Reading a plan item returns dates, basis and derived
    status": pi-1 reports the four dates, SLA basis 2027-02-20 with source
    committed, derived status atRisk, atRisk true, overdue false and
    jeopardy true (forecast 2027-02-25 against the basis before it passes)."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(dsql)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, 0, 0, tzinfo=UTC))

    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["productOrderItemId"] == "1"
    assert body["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["actualDate"] is None
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["slaBasisSource"] == "committed"
    assert body["derivedStatus"] == "atRisk"
    assert body["atRisk"] is True
    assert body["overdue"] is False
    assert body["jeopardy"] is True
    assert body["jeopardySources"] == ["slippage"]
    # dueDate is retained as the requested-date alias.
    assert body["dueDate"] == body["requestedDate"]


def test_job_read_at_boundary_instant_reports_overdue_and_clears_slippage_jeopardy(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "Passing the SLA basis date makes an incomplete item
    Overdue" on a single-resource read before the next sweep: with basis
    2027-02-20 and the clock at 2027-02-21 00:00:00Z the read reports
    derivedStatus overdue, overdue true, atRisk false and clears the
    time-derived slippage jeopardy (jeopardy false, no sources)."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(dsql)
    _freeze_now(monkeypatch, datetime(2027, 2, 21, 0, 0, tzinfo=UTC))

    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["actualDate"] is None
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["slaBasisSource"] == "committed"
    assert body["derivedStatus"] == "overdue"
    assert body["overdue"] is True
    assert body["atRisk"] is False
    assert body["jeopardy"] is False
    assert body["jeopardySources"] == []


def test_job_read_recomputes_without_writing(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads recompute derived status at request time and write nothing: the
    persisted row keeps its pre-sweep derived_status/at_risk and the only
    statements the read issues are SELECTs."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(dsql)
    _freeze_now(monkeypatch, datetime(2027, 2, 21, 0, 0, tzinfo=UTC))
    row = dsql.tables["orchestration_plan_item"][0]
    before = dict(row)
    dsql.executed.clear()

    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    assert _body(result)["derivedStatus"] == "overdue"
    # The persisted row is untouched (still the pre-sweep values).
    assert row == before
    assert row["derived_status"] == "atRisk"
    assert row["overdue"] is False
    assert all(
        sql.lstrip().upper().startswith("SELECT") for sql, _params in dsql.executed
    )


def test_job_read_applies_live_at_risk_window(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The at-risk window is read live at each read: forecast 2027-02-18
    against basis 2027-02-20 is onTrack at window 0 and atRisk at a 10-day
    window. Slippage jeopardy stays strict (forecast > basis), so neither
    case raises it."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(
        dsql,
        forecast_date="2027-02-18T00:00:00+00:00",
        derived_status="onTrack",
        at_risk=False,
        slippage_jeopardy=False,
        jeopardy=False,
    )
    _freeze_now(monkeypatch, datetime(2027, 2, 10, 0, 0, tzinfo=UTC))

    strict = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert strict["statusCode"] == 200
    strict_body = _body(strict)
    assert strict_body["derivedStatus"] == "onTrack"
    assert strict_body["atRisk"] is False
    assert strict_body["overdue"] is False
    assert strict_body["jeopardy"] is False
    assert strict_body["jeopardySources"] == []

    scheduling_config.set_scheduling_defaults_reader(
        _FixedSchedulingDefaults(at_risk_window_days=10)
    )
    wide = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert wide["statusCode"] == 200
    wide_body = _body(wide)
    assert wide_body["derivedStatus"] == "atRisk"
    assert wide_body["atRisk"] is True
    assert wide_body["overdue"] is False
    assert wide_body["jeopardy"] is False
    assert wide_body["jeopardySources"] == []

    scheduling_config.set_scheduling_defaults_reader(_FixedSchedulingDefaults())
    reset_body = _body(
        reads.retrieve_job_handler(
            make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
        )
    )
    assert reset_body["derivedStatus"] == "onTrack"


def test_job_read_uses_lead_time_fallback_when_no_committed_date(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "Fallback applies until a committed date is set": an
    order accepted 2027-01-15 with the 14-day snapshot lead time and no
    committed date exposes SLA basis 2027-01-29 source leadTimeFallback,
    committedDate null and the four dates."""
    _seed_plan_with_snapshot(
        dsql, acceptance_date="2027-01-15T09:30:00+00:00", lead_time_days=14
    )
    _seed_dated_item(
        dsql,
        state="pending",
        committed_date=None,
        forecast_date="2027-01-29T00:00:00+00:00",
        derived_status="onTrack",
        at_risk=False,
        slippage_jeopardy=False,
        jeopardy=False,
    )
    _freeze_now(monkeypatch, datetime(2027, 1, 20, 0, 0, tzinfo=UTC))

    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert body["committedDate"] is None
    assert body["forecastDate"] == "2027-01-29T00:00:00+00:00"
    assert body["actualDate"] is None
    assert body["slaBasisDate"] == "2027-01-29T00:00:00+00:00"
    assert body["slaBasisSource"] == "leadTimeFallback"
    assert body["derivedStatus"] == "onTrack"
    assert body["atRisk"] is False
    assert body["overdue"] is False


def test_job_read_completed_item_reports_actual_as_forecast_and_complete_status(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed item's forecast equals its actual date and it derives
    complete; final-state exclusion clears the time-derived jeopardy sources
    (even if the persisted row still carried them)."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(
        dsql,
        state="completed",
        actual_date="2027-02-10T12:00:00+00:00",
        forecast_date="2027-01-29T00:00:00+00:00",
        derived_status="atRisk",
        at_risk=True,
        slippage_jeopardy=True,
        jeopardy=True,
    )
    _freeze_now(monkeypatch, datetime(2027, 2, 12, 0, 0, tzinfo=UTC))

    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["actualDate"] == "2027-02-10T12:00:00+00:00"
    assert body["forecastDate"] == body["actualDate"]
    assert body["derivedStatus"] == "complete"
    assert body["atRisk"] is False
    assert body["overdue"] is False
    assert body["jeopardy"] is False
    assert body["jeopardySources"] == []


def test_retrieve_process_flow_exposes_acceptance_date_lead_time_and_recomputed_jobs(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "The plan graph reflects recomputed dates from the
    projection": the process flow reports acceptanceDate and leadTimeDays and
    its embedded job carries the recomputed derived status at read time."""
    _seed_plan_with_snapshot(
        dsql, acceptance_date="2027-01-15T00:00:00+00:00", lead_time_days=14
    )
    _seed_dated_item(dsql)
    _freeze_now(monkeypatch, datetime(2027, 2, 21, 0, 0, tzinfo=UTC))

    result = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["acceptanceDate"] == "2027-01-15T00:00:00+00:00"
    assert body["leadTimeDays"] == 14
    job = body["job"][0]
    assert job["derivedStatus"] == "overdue"
    assert job["overdue"] is True
    assert job["atRisk"] is False
    assert job["jeopardy"] is False
    assert job["slaBasisSource"] == "committed"
    assert job["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert job["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert job["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert job["actualDate"] is None


def test_list_process_flow_jobs_recomputes_from_the_plan_snapshot(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /processFlow/{id}/job uses the plan snapshot for the lead-time
    fallback and exposes the new job attributes."""
    _seed_plan_with_snapshot(
        dsql, acceptance_date="2027-01-15T00:00:00+00:00", lead_time_days=14
    )
    _seed_dated_item(
        dsql,
        committed_date=None,
        forecast_date="2027-01-29T00:00:00+00:00",
        derived_status="onTrack",
        at_risk=False,
        slippage_jeopardy=False,
        jeopardy=False,
        product_order_item_id="poi-9",
    )
    _freeze_now(monkeypatch, datetime(2027, 1, 20, 0, 0, tzinfo=UTC))

    result = reads.list_process_flow_job_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}/job"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["productOrderItemId"] == "poi-9"
    assert body[0]["slaBasisDate"] == "2027-01-29T00:00:00+00:00"
    assert body[0]["slaBasisSource"] == "leadTimeFallback"
    assert body[0]["derivedStatus"] == "onTrack"
    assert body[0]["committedDate"] is None


def test_list_jobs_recomputes_dates_from_each_items_plan(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /job maps every item through its own plan snapshot and recomputes
    the derived values at the request clock."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(dsql)
    _freeze_now(monkeypatch, datetime(2027, 2, 21, 0, 0, tzinfo=UTC))

    result = reads.list_job_handler(
        make_api_event(
            method="GET", path=f"{BASE}/job", query_string=f"orderId={PRODUCT_ORDER_ID}"
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["derivedStatus"] == "overdue"
    assert body[0]["slaBasisSource"] == "committed"
    assert body[0]["productOrderItemId"] == "1"


def test_fields_allowlist_extends_to_new_job_and_process_flow_attributes(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fields= allow-list accepts the new Job and ProcessFlow attributes;
    an unknown job attribute is still a TMF 400."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(dsql)
    _freeze_now(monkeypatch, datetime(2027, 2, 10, 0, 0, tzinfo=UTC))

    job_fields = (
        "derivedStatus,jeopardySources,slaBasisDate,slaBasisSource,atRisk,overdue,"
        "requestedDate,committedDate,forecastDate,actualDate,productOrderItemId"
    )
    job_result = reads.retrieve_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/job/{ITEM_ID}",
            query_string=f"fields={job_fields}",
        ),
        None,
    )
    assert job_result["statusCode"] == 200
    job_body = _body(job_result)
    assert set(job_body) == {
        "id",
        "href",
        "@type",
        "state",
        "processFlowId",
        "derivedStatus",
        "jeopardySources",
        "slaBasisDate",
        "slaBasisSource",
        "atRisk",
        "overdue",
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "productOrderItemId",
    }
    assert job_body["derivedStatus"] == "atRisk"
    assert job_body["jeopardySources"] == ["slippage"]
    assert "attempt" not in job_body

    plan_result = reads.retrieve_process_flow_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow/{PLAN_ID}",
            query_string="fields=acceptanceDate,leadTimeDays",
        ),
        None,
    )
    assert plan_result["statusCode"] == 200
    assert set(_body(plan_result)) == {
        "id",
        "href",
        "@type",
        "state",
        "acceptanceDate",
        "leadTimeDays",
    }

    unknown_job_field = reads.retrieve_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/job/{ITEM_ID}",
            query_string="fields=bogusAttr",
        ),
        None,
    )
    assert unknown_job_field["statusCode"] == 400
    assert _body(unknown_job_field)["reason"] == "InvalidInput"


@pytest.mark.parametrize(
    "path",
    [
        f"{BASE}/job/{ITEM_ID}",
        f"{BASE}/processFlow/{PLAN_ID}",
    ],
)
def test_pm_role_read_returns_403_with_no_dates_or_derived_status(
    path: str, as_caller: Any, vp: Any, dsql: Any
) -> None:
    """Spec scenario "A caller without orchestration read authorization is
    refused": a PM-role caller gets 403 with a TMF-shaped error body carrying
    none of the dates, SLA basis or derived status."""
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(dsql)
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)

    result = reads.retrieve_job_handler(make_api_event(method="GET", path=path), None)
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    for leaked in (
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "atRisk",
        "overdue",
        "jeopardySources",
        "acceptanceDate",
        "leadTimeDays",
    ):
        assert leaked not in body


def test_unauthenticated_job_read_is_401_with_no_item_data(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "An unauthenticated plan read is refused": a missing
    token yields 401 TMF-shaped with no dates, basis or derived status."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def raise_401(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_401)
    _seed_plan_with_snapshot(dsql)
    _seed_dated_item(dsql)
    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"]
    assert body["reason"]
    assert "requestedDate" not in body
    assert "derivedStatus" not in body


def test_missing_token_is_401_tmf_shape(
    dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client without a token is rejected 401 TMF-shaped on every read."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def raise_401(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_401)
    result = reads.list_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow"), None
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"]
    assert body["reason"]


# ==========================================================================
# add-capability-registry (task 3.5) — resolved capability routing on reads
# ==========================================================================

MANUAL_TASK_ID = "c3d4e5f6-0000-4000-8000-0000000000e7"
SENTINEL = "SENTINEL-COMPLETION-DATA-7h2k9q"

AUTOMATED_ROUTING: dict[str, Any] = {
    "capability_name": "activateService",
    "adapter_kind": "automated",
    "adapter_id": "ca-acme-activate",
    "routing_rule_id": "route-1",
    "resolved_system_id": "acme-fulfillment",
    "resolved_operation": "activateService",
    "resolved_completion_mode": "callback",
    "resolved_at": "2026-12-20T00:00:00+00:00",
    "manual_task_id": None,
    "completion_data": None,
}
MANUAL_ROUTING: dict[str, Any] = {
    "capability_name": "provisionDevice",
    "adapter_kind": "manual",
    "adapter_id": None,
    "routing_rule_id": None,
    "resolved_system_id": None,
    "resolved_operation": None,
    "resolved_completion_mode": None,
    "resolved_at": "2026-12-20T00:00:00+00:00",
    "manual_task_id": MANUAL_TASK_ID,
    "completion_data": None,
}


def _seed_routed_item(
    dsql: Any,
    *,
    routing: dict[str, Any] | None = None,
    **item_kwargs: Any,
) -> None:
    """Seed a plan item through the shared helper, then stamp the pinned
    capability columns (``conftest.py`` is outside this task's ``[files:]``
    list, so the columns cannot be added to ``seed_item``)."""
    seed_item(dsql, **item_kwargs)
    if routing:
        dsql.tables["orchestration_plan_item"][-1].update(routing)


def test_automated_item_read_reports_capability_and_adapter(dsql: Any) -> None:
    """Spec scenario "An automated item read reports its capability and
    adapter": the response reports capability, adapterKind ``automated``,
    adapterId, routingRuleId, systemId and operation, and no manualTaskId or
    completionData."""
    seed_plan(dsql)
    _seed_routed_item(dsql, state="completed", routing=AUTOMATED_ROUTING)
    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body.get("capability") == "activateService"
    assert body.get("adapterKind") == "automated"
    assert body.get("adapterId") == "ca-acme-activate"
    assert body.get("routingRuleId") == "route-1"
    assert body.get("systemId") == "acme-fulfillment"
    assert body.get("operation") == "activateService"
    assert "manualTaskId" not in body
    assert "completionData" not in body


def test_manual_item_read_reports_manual_kind_and_its_task(dsql: Any) -> None:
    """Spec scenario "A manual item read reports manual kind and its task":
    capability, adapterKind ``manual`` and manualTaskId, with no adapter id,
    routing-rule id, system id or operation."""
    seed_plan(dsql)
    _seed_routed_item(dsql, state="waiting", routing=MANUAL_ROUTING)
    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body.get("capability") == "provisionDevice"
    assert body.get("adapterKind") == "manual"
    assert body.get("manualTaskId") == MANUAL_TASK_ID
    for absent in ("adapterId", "routingRuleId", "systemId", "operation"):
        assert absent not in body, absent


def test_fixed_system_item_read_reports_no_capability(dsql: Any) -> None:
    """Spec scenario "Fixed-system call steps keep working unchanged": an
    item with no pinned capability columns reports none of the resolved-
    routing fields and no completionData."""
    seed_plan(dsql)
    seed_item(dsql)  # fixed-system item: no pinned capability columns
    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    for absent in (
        "capability",
        "adapterKind",
        "adapterId",
        "routingRuleId",
        "systemId",
        "operation",
        "manualTaskId",
        "completionData",
    ):
        assert absent not in body, absent


@pytest.mark.parametrize(
    ("handler", "path"),
    [
        (reads.retrieve_job_handler, f"{BASE}/job/{ITEM_ID}"),
        (reads.list_job_handler, f"{BASE}/job"),
        (reads.retrieve_process_flow_handler, f"{BASE}/processFlow/{PLAN_ID}"),
        (reads.list_process_flow_job_handler, f"{BASE}/processFlow/{PLAN_ID}/job"),
    ],
)
def test_caller_without_read_authorization_cannot_see_resolved_routing(
    handler: Any, path: str, as_caller: Any, vp: Any, dsql: Any
) -> None:
    """Spec scenario "A caller without orchestration read authorization
    cannot read resolved routing": a customer-project-manager caller gets 403
    TMF-shaped and no capability, adapter, routing-rule or completion data."""
    seed_plan(dsql)
    _seed_routed_item(
        dsql,
        state="completed",
        routing={**AUTOMATED_ROUTING, "completion_data": {"serialNumber": SENTINEL}},
    )
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    result = handler(make_api_event(method="GET", path=path), None)
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    serialized = json.dumps(body)
    for value in (
        "activateService",
        "ca-acme-activate",
        "route-1",
        "acme-fulfillment",
        SENTINEL,
    ):
        assert value not in serialized, value
    assert "capability" not in body
    assert "adapterKind" not in body
    assert "completionData" not in body


def test_job_fields_selection_keeps_identity_and_accepts_resolved_fields(
    dsql: Any,
) -> None:
    """``fields=`` allow-list includes the resolved-routing attributes and
    keeps the identity fields; selection excludes unselected attributes."""
    seed_plan(dsql)
    _seed_routed_item(
        dsql,
        state="completed",
        routing={**MANUAL_ROUTING, "completion_data": {"serialNumber": "SN-12345"}},
    )
    selected = reads.retrieve_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/job/{ITEM_ID}",
            query_string="fields=capability,completionData",
        ),
        None,
    )
    assert selected["statusCode"] == 200
    body = _body(selected)
    assert set(body) == {
        "id",
        "href",
        "@type",
        "state",
        "processFlowId",
        "capability",
        "completionData",
    }
    assert body["capability"] == "provisionDevice"
    assert body["completionData"] == {"serialNumber": "SN-12345"}

    everything = reads.list_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/job",
            query_string=(
                "fields=capability,adapterKind,adapterId,routingRuleId,"
                "systemId,operation,manualTaskId,completionData"
            ),
        ),
        None,
    )
    assert everything["statusCode"] == 200
    listed = _body(everything)[0]
    assert listed["id"] == ITEM_ID
    assert listed["href"]
    assert listed["@type"] == "Job"
    assert listed["state"] == "completed"
    assert listed["processFlowId"] == PLAN_ID
    assert listed["capability"] == "provisionDevice"
    assert listed["adapterKind"] == "manual"
    assert listed["manualTaskId"] == MANUAL_TASK_ID
    assert listed["completionData"] == {"serialNumber": "SN-12345"}
    # Manual items carry no adapter ids — the selected fields are simply absent.
    assert "adapterId" not in listed
    assert "routingRuleId" not in listed
    assert "systemId" not in listed
    assert "operation" not in listed


def test_unknown_fields_attribute_on_job_read_is_400(dsql: Any) -> None:
    """An unknown ``fields=`` attribute is a TMF 400 naming it (the allow-list
    was extended, never opened)."""
    seed_plan(dsql)
    seed_item(dsql)
    result = reads.list_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/job",
            query_string="fields=capability,bogusAttr",
        ),
        None,
    )
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "InvalidInput"
    assert "bogusAttr" in body["message"]


def test_completion_data_is_returned_only_by_authorized_job_reads_and_never_logged(
    dsql: Any, caplog: Any
) -> None:
    """Threat-model I-2/I-3: completionData is returned by the authorized job
    reads (retrieve, list, embedded processFlow job graph, processFlow jobs)
    and never reaches the logs; the plan collection embeds no jobs."""
    seed_plan(dsql)
    _seed_routed_item(
        dsql,
        state="completed",
        routing={**MANUAL_ROUTING, "completion_data": {"serialNumber": SENTINEL}},
    )
    caplog.set_level(logging.DEBUG)

    retrieved = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert retrieved["statusCode"] == 200
    assert _body(retrieved).get("completionData") == {"serialNumber": SENTINEL}

    listed = reads.list_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/job",
            query_string=f"orderId={PRODUCT_ORDER_ID}",
        ),
        None,
    )
    assert listed["statusCode"] == 200
    assert _body(listed)[0].get("completionData") == {"serialNumber": SENTINEL}

    graph = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}"), None
    )
    assert graph["statusCode"] == 200
    assert _body(graph)["job"][0].get("completionData") == {"serialNumber": SENTINEL}

    subresource = reads.list_process_flow_job_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}/job"), None
    )
    assert subresource["statusCode"] == 200
    assert _body(subresource)[0].get("completionData") == {"serialNumber": SENTINEL}

    plans = reads.list_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow"), None
    )
    assert plans["statusCode"] == 200
    assert SENTINEL not in plans["body"]

    assert SENTINEL not in caplog.text


def test_audit_entity_exists_checks_manual_tasks(dsql: Any) -> None:
    """Design §6: ``_audit_entity_exists`` also probes ``load_manual_task``
    (a manualTask entityId resolves 200) and ``_AUDIT_ENTITY_TYPES`` picks up
    the widened py-common ``manualTask`` vocabulary; unknown ids stay 404."""
    assert "manualTask" in reads._AUDIT_ENTITY_TYPES
    seed_plan(dsql)
    seed_item(dsql)
    task_id = repository.insert_manual_task(
        dsql,
        plan_item_id=ITEM_ID,
        plan_id=PLAN_ID,
        product_order_id=PRODUCT_ORDER_ID,
        service_order_id=SERVICE_ORDER_ID,
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        site_id="site-a",
        capability="provisionDevice",
        characteristics=[{"name": "model", "value": "X100"}],
    )
    existing = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=f"entityId={task_id}&entityType=manualTask",
        ),
        None,
    )
    assert existing["statusCode"] == 200
    assert _body(existing) == []

    unknown = reads.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string="entityId=00000000-0000-4000-8000-0000000000ff",
        ),
        None,
    )
    assert unknown["statusCode"] == 404
    assert _body(unknown)["reason"] == "NotFound"


# --------------------------------------------------------------------------
# FakeDSQL extensions owned by this task (design §13 test doubles)
# --------------------------------------------------------------------------


def test_fakedb_jsonb_round_trips_completion_data_and_characteristics(
    dsql: Any,
) -> None:
    """The fake parses ``completion_data`` and ``characteristics`` the way
    psycopg deserializes jsonb: the repository binds JSON strings and reads
    back a dict/list."""
    seed_plan(dsql)
    seed_item(dsql, state="waiting")
    completion = {"serialNumber": "SN-12345", "notes": ["a", "b"]}
    assert repository.complete_item_from_manual(
        dsql, ITEM_ID, completion_data=completion
    )
    item = repository.load_item(dsql, ITEM_ID)
    assert item is not None
    assert item.get("completion_data") == completion

    characteristics = [{"name": "model", "value": "X100"}]
    task_id = repository.insert_manual_task(
        dsql,
        plan_item_id=ITEM_ID,
        plan_id=PLAN_ID,
        product_order_id=PRODUCT_ORDER_ID,
        service_order_id=SERVICE_ORDER_ID,
        service_order_item_id=SERVICE_ORDER_ITEM_ID,
        site_id="site-a",
        capability="provisionDevice",
        characteristics=characteristics,
    )
    task = repository.load_manual_task(dsql, task_id)
    assert task is not None
    assert task.get("characteristics") == characteristics


def test_fakedb_orders_manual_tasks_by_created_at_desc_then_id_desc(dsql: Any) -> None:
    """The fake accepts the contract's multi-key ``ORDER BY created_at DESC,
    id DESC`` with per-key directions: newest first, id descending as the
    tie-breaker."""
    seed_plan(dsql)
    seed_item(dsql)
    base: dict[str, Any] = {
        "plan_item_id": ITEM_ID,
        "plan_id": PLAN_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "service_order_id": SERVICE_ORDER_ID,
        "service_order_item_id": SERVICE_ORDER_ITEM_ID,
        "site_id": None,
        "capability": "provisionDevice",
        "state": "open",
        "characteristics": [],
        "completed_at": None,
        "completed_by": None,
        "updated_at": "2026-12-20T00:00:00+00:00",
    }
    dsql.seed(
        "orchestration_manual_task",
        [
            {
                **base,
                "id": "c3d4e5f6-0000-4000-8000-000000000001",
                "created_at": "2027-01-02T00:00:00+00:00",
            },
            {
                **base,
                "id": "c3d4e5f6-0000-4000-8000-000000000003",
                "created_at": "2027-01-02T00:00:00+00:00",
            },
            {
                **base,
                "id": "c3d4e5f6-0000-4000-8000-000000000002",
                "created_at": "2027-01-03T00:00:00+00:00",
            },
        ],
    )
    total, tasks = repository.list_manual_tasks(dsql, offset=0, limit=50)
    assert total == 3
    assert [task["id"] for task in tasks] == [
        "c3d4e5f6-0000-4000-8000-000000000002",
        "c3d4e5f6-0000-4000-8000-000000000003",
        "c3d4e5f6-0000-4000-8000-000000000001",
    ]


def test_fakedb_applies_manual_task_ddl_defaults(dsql: Any) -> None:
    """The fake applies the ``orchestration_manual_task`` DDL defaults for a
    path that omits them: state ``open``, characteristics ``[]``, nullable
    completion fields, server timestamps and a generated uuid id."""
    dsql.execute(
        "INSERT INTO orchestration_manual_task "
        "(plan_item_id, plan_id, product_order_id, service_order_id, "
        "service_order_item_id, capability) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (
            ITEM_ID,
            PLAN_ID,
            PRODUCT_ORDER_ID,
            SERVICE_ORDER_ID,
            SERVICE_ORDER_ITEM_ID,
            "provisionDevice",
        ),
    )
    rows = dsql.tables["orchestration_manual_task"]
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "open"
    assert row["characteristics"] == []
    assert row["completed_at"] is None
    assert row["completed_by"] is None
    assert isinstance(row["created_at"], datetime)
    assert isinstance(row["updated_at"], datetime)
    task_id = str(row["id"])
    uuid.UUID(task_id)
    loaded = repository.load_manual_task(dsql, task_id)
    assert loaded is not None
    assert loaded["state"] == "open"
    assert loaded["characteristics"] == []


# ==========================================================================
# Site on the read surface (bind-plan-items-to-their-site task 1.3)
# ==========================================================================

_SITE_RETRY: dict[str, Any] = {
    "maxAttempts": 3,
    "initialInterval": "PT30S",
    "backoffCoefficient": 2.0,
    "maxInterval": "PT15M",
}


def _four_step_non_fan_out_steps() -> list[dict[str, Any]]:
    """The spec's four-step pattern (R1.1) with no per-site fan-out group."""
    return [
        {
            "id": "pilot-check",
            "kind": "manualTask",
            "assigneeRole": "orderOperations",
            "taskType": "pilotCheck",
            "dependsOn": [],
            "retryPolicy": _SITE_RETRY,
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
            "retryPolicy": _SITE_RETRY,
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
            "retryPolicy": _SITE_RETRY,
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
            "retryPolicy": _SITE_RETRY,
            "timeout": "P3D",
            "ponr": True,
        },
    ]


def _product_order() -> dict[str, Any]:
    """The minimal product-ordering read the plan builder consumes (anchors
    and one item, no dependency edges)."""
    return {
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


def _build_three_site_plan(
    dsql: Any,
    upstream: Any,
    catalog: Any,
    publisher: Any,
    product_ordering: Any,
) -> tuple[str, list[dict[str, Any]]]:
    """Build the 12-item three-site plan through the real builder, so the
    read surface is pinned against a plan whose items actually carry their
    recorded site (task 1.1's binding)."""
    product_ordering.orders[PRODUCT_ORDER_ID] = _product_order()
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
        SERVICE_ORDER_ID, correlation_id="corr-site-reads"
    )
    assert result.created is True
    assert len(result.items) == 12
    return str(result.plan["id"]), result.items


def test_orchestration__reads_events_manual_tasks_carry_site__reading_a_plan_item_reports_its_recorded_site(
    dsql: Any,
) -> None:
    """R3.1: ``job_to_resource`` and ``GET /job/{id}`` report ``siteId``
    ``site-a`` for an item recording ``site-a``."""
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, site_id="site-a", state="running")
    item = repository.load_item(dsql, ITEM_ID)
    assert item is not None
    assert reads.job_to_resource(item)["siteId"] == "site-a"

    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == ITEM_ID
    assert body["siteId"] == "site-a"


def test_orchestration__reads_events_manual_tasks_carry_site__plan_items_are_filterable_by_site(
    dsql: Any, upstream: Any, catalog: Any, publisher: Any, product_ordering: Any
) -> None:
    """R3.2: filtering the 12-item three-site plan by ``siteId`` ``site-a``
    returns exactly the ``pilot-check``, ``cosmos-activate``,
    ``oso-activate`` and ``service-live`` items of ``site-a`` with
    ``X-Total-Count`` 4 and ``X-Result-Count`` 4, over the existing bound
    ``site_id = %s`` predicate."""
    plan_id, items = _build_three_site_plan(
        dsql, upstream, catalog, publisher, product_ordering
    )
    assert {item["site_id"] for item in items} == {"site-a", "site-b", "site-c"}
    expected_steps = {
        "pilot-check",
        "cosmos-activate",
        "oso-activate",
        "service-live",
    }
    dsql.executed.clear()

    result = reads.list_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job", query_string="siteId=site-a"),
        None,
    )
    assert result["statusCode"] == 200
    headers = {key.lower(): value for key, value in result["headers"].items()}
    assert headers["x-total-count"] == "4"
    assert headers["x-result-count"] == "4"
    body = _body(result)
    assert len(body) == 4
    assert {job["stepId"] for job in body} == expected_steps
    assert {job["siteId"] for job in body} == {"site-a"}
    assert {job["serviceOrderItemId"] for job in body} == {"soi-a"}

    subresource = reads.list_process_flow_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow/{plan_id}/job",
            query_string="siteId=site-a",
        ),
        None,
    )
    assert subresource["statusCode"] == 200
    sub_headers = {key.lower(): value for key, value in subresource["headers"].items()}
    assert sub_headers["x-total-count"] == "4"
    assert sub_headers["x-result-count"] == "4"
    sub_body = _body(subresource)
    assert {job["stepId"] for job in sub_body} == expected_steps
    assert {job["siteId"] for job in sub_body} == {"site-a"}

    # The existing bound predicate: the site value is a parameter and never
    # appears in the SQL text.
    site_predicates = [
        (sql, params) for sql, params in dsql.executed if "site_id = %s" in sql
    ]
    assert site_predicates
    for sql, params in site_predicates:
        assert "site-a" not in sql
        assert params is not None
        assert "site-a" in params
    assert all("site-a" not in sql for sql, _params in dsql.executed)


def test_orchestration__reads_events_manual_tasks_carry_site__stored_without_site_plan_filter_matches_nothing(
    dsql: Any,
) -> None:
    """R3.2 edge: a plan stored without sites filtered by ``siteId`` matches
    zero items (``X-Total-Count`` 0, ``X-Result-Count`` 0)."""
    seed_plan(dsql)
    seed_item(dsql, item_id="pi-1", service_order_item_id="soi-a", site_id=None)
    seed_item(dsql, item_id="pi-2", service_order_item_id="soi-b", site_id=None)

    across_plans = reads.list_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job", query_string="siteId=site-a"),
        None,
    )
    assert across_plans["statusCode"] == 200
    assert _body(across_plans) == []
    headers = {key.lower(): value for key, value in across_plans["headers"].items()}
    assert headers["x-total-count"] == "0"
    assert headers["x-result-count"] == "0"

    subresource = reads.list_process_flow_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow/{PLAN_ID}/job",
            query_string="siteId=site-a",
        ),
        None,
    )
    assert subresource["statusCode"] == 200
    assert _body(subresource) == []
    sub_headers = {key.lower(): value for key, value in subresource["headers"].items()}
    assert sub_headers["x-total-count"] == "0"
    assert sub_headers["x-result-count"] == "0"


def test_orchestration__reads_events_manual_tasks_carry_site__item_without_site_reports_no_site(
    dsql: Any,
) -> None:
    """R3.3: an item stored without a site reports no ``siteId`` attribute —
    on the job read and on the embedded jobs of the plan read."""
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, site_id=None)
    result = reads.retrieve_job_handler(
        make_api_event(method="GET", path=f"{BASE}/job/{ITEM_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == ITEM_ID
    assert "siteId" not in body

    plan = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}"), None
    )
    assert plan["statusCode"] == 200
    jobs = _body(plan)["job"]
    assert len(jobs) == 1
    assert all("siteId" not in job for job in jobs)


def test_orchestration__stored_plans_are_not_rewritten__stored_without_site_plan_reads_back_unchanged(
    dsql: Any,
) -> None:
    """R4.1: a stored-without-site plan reads back unchanged — every item
    still reports no site, the item count is unchanged, and nothing is
    written."""
    seed_plan(dsql)
    seed_item(
        dsql,
        item_id="pi-1",
        service_order_item_id="soi-a",
        site_id=None,
        step_id="pilot-check",
    )
    seed_item(
        dsql,
        item_id="pi-2",
        service_order_item_id="soi-b",
        site_id=None,
        step_id="pilot-check",
    )
    before = {row["id"]: dict(row) for row in dsql.tables["orchestration_plan_item"]}
    dsql.executed.clear()

    plan_result = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}"), None
    )
    assert plan_result["statusCode"] == 200
    plan_body = _body(plan_result)
    assert len(plan_body["job"]) == 2
    assert all("siteId" not in job for job in plan_body["job"])

    jobs_result = reads.list_process_flow_job_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}/job"), None
    )
    assert jobs_result["statusCode"] == 200
    jobs_body = _body(jobs_result)
    assert len(jobs_body) == 2
    assert all("siteId" not in job for job in jobs_body)

    assert len(dsql.tables["orchestration_plan_item"]) == 2
    after = {row["id"]: dict(row) for row in dsql.tables["orchestration_plan_item"]}
    assert after == before
    for sql, _params in dsql.executed:
        assert sql.lstrip().upper().startswith(("SELECT", "WITH"))


def test_orchestration__plan_read_reports_attributes_and_omits_process_flow_specification__reading_a_plan_reports_no_process_flow_specification(
    dsql: Any,
) -> None:
    """R5.1: the plan read reports its identity, state, service order,
    product order, generation, jeopardy and embedded items and carries no
    ``processFlowSpecification``."""
    seed_plan(dsql, state="active", generation=2, jeopardy=True)
    seed_item(dsql, item_id=ITEM_ID, site_id="site-a")
    result = reads.retrieve_process_flow_handler(
        make_api_event(method="GET", path=f"{BASE}/processFlow/{PLAN_ID}"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    for attribute in (
        "id",
        "href",
        "@type",
        "state",
        "serviceOrderId",
        "productOrderId",
        "generation",
        "jeopardy",
    ):
        assert attribute in body, attribute
    assert body["id"] == PLAN_ID
    assert body["href"] == f"{BASE}/processFlow/{PLAN_ID}"
    assert body["@type"] == "ProcessFlow"
    assert body["state"] == "active"
    assert body["serviceOrderId"] == SERVICE_ORDER_ID
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["generation"] == 2
    assert body["jeopardy"] is True
    assert len(body["job"]) == 1
    assert body["job"][0]["id"] == ITEM_ID
    assert "processFlowSpecification" not in body


def test_orchestration__plan_read_reports_attributes_and_omits_process_flow_specification__selecting_optional_attribute_returns_no_value(
    dsql: Any,
) -> None:
    """R5.2: ``fields=processFlowSpecification`` returns 200 with the plan's
    identity attributes and no ``processFlowSpecification`` value."""
    seed_plan(dsql)
    seed_item(dsql)
    result = reads.retrieve_process_flow_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/processFlow/{PLAN_ID}",
            query_string="fields=processFlowSpecification",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert set(body) == {"id", "href", "@type", "state"}
    assert "processFlowSpecification" not in body


def test_orchestration__reads_events_manual_tasks_carry_site__site_id_stays_in_fields_allow_lists(
    dsql: Any,
) -> None:
    """``siteId`` stays in ``_JOB_FIELDS`` and ``_MANUAL_TASK_FIELDS`` and
    selects the recorded site on a job read."""
    assert "siteId" in reads._JOB_FIELDS
    assert "siteId" in manual_tasks._MANUAL_TASK_FIELDS
    seed_plan(dsql)
    seed_item(dsql, item_id=ITEM_ID, site_id="site-a")
    result = reads.retrieve_job_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/job/{ITEM_ID}",
            query_string="fields=siteId",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert set(body) == {
        "id",
        "href",
        "@type",
        "state",
        "processFlowId",
        "siteId",
    }
    assert body["siteId"] == "site-a"
