"""Contract test: the orchestration API vs contracts/openapi/orchestration.yaml.

Task 8.1 of add-orchestration. Schemathesis drives the real
``orchestration.router.handler`` (via the WSGI adapter in
``orchestration_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``ProcessFlow`` / ``Job`` / ``FalloutTask`` /
``OrderStatus`` resource schemas, the TMF630 conventions (``offset``/``limit``
paging with ``X-Total-Count`` / ``X-Result-Count``, ``fields=`` selection) and
the closed command payloads (``additionalProperties: false`` — TM-ORCH-08).

The harness runs a **healthy order-operations** configuration (see
``orchestration_wsgi.py``): a verified orderOperations caller is injected in
place of JWT verification and the policy client returns ``ALLOW`` by default.
The paths that are therefore **unreachable in this harness** — and covered by
the unit suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/orchestration/tests/test_router.py``
  (``test_missing_token_is_401_tmf_shape_on_every_route``) covers the router
  wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the audit behaviour is covered by
  ``packages/py-common/tests/test_policy.py`` and
  ``services/orchestration/tests/test_router.py``;
- **503** (upstream / catalog unavailable): the explicit shape tests below
  script the client fakes (``set_upstream`` / ``set_catalog``) and assert the
  503 leg; the mapping rules are covered by
  ``services/orchestration/tests/test_clients.py``.

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/
500/503), the closed command payloads (TM-ORCH-08 mass-assignment keys → 400
naming the key), the required ``Idempotency-Key`` + gateway replay on the six
commands, the paging headers, ``fields=``, the plan-building flows (build /
duplicate / multi-site), the amendment / cancellation / hold / fallout-action
flows and the event envelope invariants. Each maps to a spec-delta scenario or
a threat-model mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_orchestration_contract.py -q

After the dev deployment (task 10.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/orchestration.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-Orchestration"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import yaml

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from orchestration_wsgi import (
    ITEM_B_ID,
    ITEM_C_ID,
    ITEM_ID,
    MANUAL_TASK_ID,
    PLAN_ID,
    PM_CALLER,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    TASK_ID,
    app,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    reset_harness,
    seed_fallout_state,
    seed_manual_task,
    set_caller,
    set_catalog,
    set_policy,
    set_upstream,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

# test-4 (identity precedent) — deterministic case generation. Schemathesis
# drives hypothesis; with a random seed the generated cases (and therefore
# which checks fire) change on every run, which made the suite a flaky gate.
# derandomize derives the seed from the test id, database=None stops replaying
# stale stored examples, and deadline=None keeps slow generated cases from
# tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

BASE = "/tmf-api/processFlowManagement/v4"
PROCESS_FLOWS = f"{BASE}/processFlow"
JOBS = f"{BASE}/job"
FALLOUT_TASKS = f"{BASE}/falloutTask"
TRIGGER = f"{BASE}/planBuildingTrigger"
ORDER_STATUS = f"{BASE}/orderStatus"


def _flow(plan_id: str = PLAN_ID) -> str:
    return f"{PROCESS_FLOWS}/{plan_id}"


def _job(item_id: str) -> str:
    return f"{JOBS}/{item_id}"


def _task(task_id: str = TASK_ID) -> str:
    return f"{FALLOUT_TASKS}/{task_id}"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    The idempotency gateway keys its records on the ``Idempotency-Key`` value
    alone. Without this reset a key generated for one operation can replay
    another operation's stored response, so one operation's result leaks into
    another's.
    """
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    # delete_item requires only the key-schema attributes, not the whole scanned
    # item. Read the key schema once and project each item onto it.
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> None:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Every command carries the contract-required ``Idempotency-Key`` header, so
    the idempotency gateway persists its records here. The table name is
    module-private (``galaxy-idempotency-orch-contract``, the harness
    constant) and isolated from the other harnesses'; the env var is restored
    on teardown so the other contract modules keep their own configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-orch-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


def _seed_product_order() -> None:
    """Seed the product-order read the plan builder consumes (task 3.4):
    acceptance 2027-01-15, requested 2027-03-31, one order item.

    The contract harness's default inventory carries the service order and the
    published pattern; add-four-date-model's plan builder now reads the product
    order once (creationDate, requestedCompletionDate, expectedCompletionDate,
    productOrderItem relationships), so the trigger tests need this read.
    """
    from orchestration import deps as orchestration_deps

    orchestration_deps.get_product_ordering_client().orders[PRODUCT_ORDER_ID] = {
        "id": PRODUCT_ORDER_ID,
        "href": (
            "/tmf-api/productOrderingManagement/v5/productOrder/"
            f"{PRODUCT_ORDER_ID}"
        ),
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
                    "productSpecification": {"id": "spec-1"},
                },
            }
        ],
    }


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> Any:
    """Fresh seeded DSQL + an empty idempotency table before every test, with
    the orchestration caller injection active for the duration.

    Each parametrized test is one operation; giving it a clean inventory and an
    empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.

    The caller injection is re-applied (and the previous one restored) around
    every test: every contract harness replaces ``galaxy_common.handler.
    authenticate`` at import and the **last-imported** harness wins
    process-wide, so in a full-suite run another component's fake would be
    active here and ``set_caller`` would not take effect (the m-0200 lesson;
    the harness's ``caller_injection`` context manager).
    """
    reset_harness()
    _clear_idempotency_table()
    _seed_product_order()
    with caller_injection():
        yield


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the other contract test modules, which
#: have their own table configuration; the flag keeps the hook a no-op there
#: instead of letting boto3 reach real AWS or clear their store.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside
    that one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored 200 for the invalid body, tripping ST201 even though the handler
    correctly rejects it. Clearing the store per case makes every generated
    case evaluate independently, which is what a conformance suite needs —
    idempotency replay semantics are covered by the explicit tests below and
    the unit tests, not here.

    Gated on ``_moto_idempotency_active``: the hook is global, so it also
    fires for the other contract test modules, which have no moto mock under
    this module's table name.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


# The harness serves the contract at /openapi.json (see orchestration_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(orchestration=schema)
def test_orchestration_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``ProcessFlow``, ``Job``, ``FalloutTask``, ``OrderStatus``) on success
    responses — including the paging headers (``X-Total-Count`` /
    ``X-Result-Count``) and the closed command payloads (``additionalProperties:
    false`` — TM-ORCH-08: a generated unknown key must be answered with a
    declared status, never silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/orchestration/tests/test_router.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour, asserted explicitly below), so the negative-auth path is
    exercised — only the "accepts a garbage token" heuristic is unreachable
    here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation:
    its premise — every schema-valid request is accepted — does not hold for
    this API. (1) The item operations take a generated ``{id}`` that references
    no seeded plan/item/task, and the handler correctly answers a TMF 404;
    (2) ``fields=`` is a free-form string whose allow-list the handler enforces
    (an unknown attribute is a correct 400); (3) the commands are
    domain-validated — a schema-valid body can still cite a service order or
    plan that does not exist (the fake inventory is the running example only),
    which the handler correctly rejects. The referential and domain validation
    is covered by the explicit tests below and
    ``services/orchestration/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# ===========================================================================
# Explicit shape tests — the deterministic cases the generated suite cannot
# guarantee (every error status, TM-ORCH-08, idempotency, paging, fields=, the
# plan-building / amendment / cancellation / hold / fallout flows, events).
# Each maps to a spec-delta scenario or a threat-model mitigation (see
# factory/test-report.md).
# ===========================================================================


def _assert_tmf_error(result, status: int) -> None:
    """The TMF ``Error`` shape: declared status, non-empty ``code``/``reason``."""
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _outbox_rows() -> list[dict]:
    return dsql().tables.get("orchestration_outbox", [])


def _clear_outbox() -> None:
    dsql().tables["orchestration_outbox"] = []


def _plan_count() -> int:
    return len(dsql().tables.get("orchestration_plan", []))


def _trigger(
    service_order_id: str = SERVICE_ORDER_ID, *, key: str = "k-trigger", **extra
):
    body = {"serviceOrderId": service_order_id, **extra}
    headers = {"Idempotency-Key": key} if key else {}
    return call("POST", TRIGGER, headers=headers, json_body=body)


def _amend(
    plan_id: str = PLAN_ID,
    *,
    revision_ref: str = "rev-2",
    key: str = "k-amend",
    **extra,
):
    body = {"revisionRef": revision_ref, **extra}
    headers = {"Idempotency-Key": key} if key else {}
    return call("POST", f"{_flow(plan_id)}/amendment", headers=headers, json_body=body)


def _cancel(
    plan_id: str = PLAN_ID, *, ref: str = "cancel-req-1", key: str = "k-cancel", **extra
):
    body = {"cancellationRef": ref, **extra}
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST", f"{_flow(plan_id)}/cancellation", headers=headers, json_body=body
    )


def _hold(plan_id: str = PLAN_ID, *, key: str = "k-hold"):
    headers = {"Idempotency-Key": key} if key else {}
    return call("POST", f"{_flow(plan_id)}/hold", headers=headers)


def _unhold(plan_id: str = PLAN_ID, *, key: str = "k-unhold"):
    headers = {"Idempotency-Key": key} if key else {}
    return call("POST", f"{_flow(plan_id)}/unhold", headers=headers)


def _act(task_id: str = TASK_ID, *, action: str = "retry", key: str = "k-act", **extra):
    body = {"action": action, **extra}
    headers = {"Idempotency-Key": key} if key else {}
    return call("POST", f"{_task(task_id)}/actions", headers=headers, json_body=body)


# ---------------------------------------------------------------------------
# Requirement: Orchestration commands and reads require orchestration
# authorization (401 / 403 / 503 — TM-ORCH-01)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", PROCESS_FLOWS),
        ("GET", _flow()),
        ("GET", f"{_flow()}/job"),
        ("GET", JOBS),
        ("GET", _job(ITEM_ID)),
        ("GET", FALLOUT_TASKS),
        ("GET", _task()),
        ("GET", f"{ORDER_STATUS}/{PRODUCT_ORDER_ID}"),
        ("POST", TRIGGER),
        ("POST", f"{_flow()}/amendment"),
        ("POST", f"{_flow()}/cancellation"),
        ("POST", f"{_flow()}/hold"),
        ("POST", f"{_flow()}/unhold"),
        ("POST", f"{_task()}/actions"),
    ],
)
def test_orchestration__auth__missing_token_is_401_on_every_route(method, path) -> None:
    """Scenario: Unauthenticated command is rejected (and every read): a
    missing bearer token is a TMF 401 with non-empty code/reason, and no state
    change (no plan created)."""
    before = _plan_count()
    result = call(
        method,
        path,
        headers={"Authorization": None},
        json_body={"serviceOrderId": SERVICE_ORDER_ID},
    )
    _assert_tmf_error(result, 401)
    assert result.body["reason"] == "MissingToken"
    assert _plan_count() == before  # no state change


def test_orchestration__auth__customer_pm_is_forbidden_on_reads() -> None:
    """Scenario: Caller without read authorization cannot read (TM-ORCH-01):
    a customerProjectManager-role caller gets 403 with NO data on every read —
    plan collection, plan by id, job, fallout task, order status."""
    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    for path in (
        PROCESS_FLOWS,
        _flow(),
        f"{_flow()}/job",
        JOBS,
        _job(ITEM_ID),
        FALLOUT_TASKS,
        _task(),
        f"{ORDER_STATUS}/{PRODUCT_ORDER_ID}",
    ):
        result = call("GET", path)
        _assert_tmf_error(result, 403)
        # No plan/item/projection/fallout data is returned.
        assert not isinstance(result.body, list)
        assert "job" not in (result.body or {})


def test_orchestration__auth__customer_pm_is_forbidden_on_commands() -> None:
    """Scenario: Caller without orchestration authorization is forbidden: a
    customerProjectManager-role caller submitting a valid command gets 403 and
    the plan is unchanged."""
    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    before = _plan_count()
    result = _amend()
    _assert_tmf_error(result, 403)
    assert _plan_count() == before  # no state change


def test_orchestration__auth__policy_unavailable_fails_closed_503_on_reads() -> None:
    """TM-ORCH-01 fail closed: a policy-service outage is a TMF 503 on reads,
    never access."""
    set_policy(raises=RuntimeError("policy service unavailable"))
    result = call("GET", PROCESS_FLOWS)
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"


def test_orchestration__auth__policy_unavailable_fails_closed_503_on_commands() -> None:
    """TM-ORCH-01 fail closed: a policy-service outage is a TMF 503 on
    commands, never access, and no state change."""
    set_policy(raises=RuntimeError("policy service unavailable"))
    before = _plan_count()
    result = _hold()
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"
    assert _plan_count() == before


# ---------------------------------------------------------------------------
# Requirement: Plans and plan items are exposed as TMF701 resources with
# TMF630 retrieval (404, paging, fields=)
# ---------------------------------------------------------------------------


def test_orchestration__read__unknown_plan_id_is_404() -> None:
    """Scenario: Unknown id returns 404: a plan id that does not exist is a
    TMF-shaped 404 with non-empty code/reason."""
    result = call("GET", _flow("00000000-0000-4000-8000-0000000000ff"))
    _assert_tmf_error(result, 404)
    assert result.body["reason"] == "NotFound"


def test_orchestration__read__unknown_job_and_task_are_404() -> None:
    result = call("GET", _job("00000000-0000-4000-8000-0000000000ff"))
    _assert_tmf_error(result, 404)
    result = call("GET", _task("00000000-0000-4000-8000-0000000000ff"))
    _assert_tmf_error(result, 404)


def test_orchestration__read__unknown_route_is_404() -> None:
    """A route that matches nothing is a TMF-shaped 404 (the router's
    unknown-route path — it addresses no protected data)."""
    result = call("GET", f"{BASE}/bogusResource")
    _assert_tmf_error(result, 404)


def test_orchestration__read__plan_by_id_returns_the_graph() -> None:
    """Scenario: Read plan by id returns the graph: the response contains the
    items with their dependencies, states, pattern version and PONR positions,
    with non-empty id, href and @type."""
    result = call("GET", _flow())
    assert result.status == 200
    body = result.body
    assert body["id"] == PLAN_ID
    assert body["href"]
    assert body["@type"] == "ProcessFlow"
    assert body["state"] == "active"
    jobs = body["job"]
    assert len(jobs) == 3
    by_step = {j["stepId"]: j for j in jobs}
    # The dependency graph is wired in the pattern's order.
    assert by_step["design-connectivity"]["dependsOn"] == []
    assert by_step["activate-security"]["dependsOn"] == [ITEM_ID]
    assert by_step["start-billing"]["dependsOn"] == [ITEM_B_ID]
    # Pattern version + PONR positions are recorded.
    assert by_step["activate-security"]["patternVersion"] == 1
    assert by_step["activate-security"]["ponr"] is True
    for job in jobs:
        assert job["id"] and job["href"] and job["@type"] == "Job"
        assert job["processFlowId"] == PLAN_ID


def test_orchestration__read__collection_is_paginated_with_totals() -> None:
    """Scenario: Collection retrieval is paginated with totals: more plans
    exist than the page size; offset/limit returns at most `limit` items and
    X-Total-Count / X-Result-Count are consistent with the query."""
    # Seed 12 plans (the default inventory has 1).
    conn = dsql()
    for i in range(11):
        conn.seed(
            "orchestration_plan",
            [
                {
                    "id": f"e2d3c4b5-0000-4000-8000-0000000000{i:02d}",
                    "service_order_id": f"so-{i}",
                    "product_order_id": f"po-{i}",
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
    result = call("GET", f"{PROCESS_FLOWS}?offset=0&limit=10")
    assert result.status == 200
    assert len(result.body) == 10
    assert result.headers["x-total-count"] == "12"
    assert result.headers["x-result-count"] == "10"
    # The second page returns the remainder.
    result = call("GET", f"{PROCESS_FLOWS}?offset=10&limit=10")
    assert result.status == 200
    assert len(result.body) == 2
    assert result.headers["x-total-count"] == "12"
    assert result.headers["x-result-count"] == "2"


def test_orchestration__read__collection_is_filterable_by_order() -> None:
    """Scenario: Collection is filterable by order: plans exist for po-1 and
    po-2; filtering by order id po-1 returns only po-1's plans."""
    conn = dsql()
    conn.seed(
        "orchestration_plan",
        [
            {
                "id": "d3c4b5a6-0000-4000-8000-000000000002",
                "service_order_id": "so-2",
                "product_order_id": "a1b2c3d4-0000-4000-8000-000000000002",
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
    result = call("GET", f"{PROCESS_FLOWS}?orderId={PRODUCT_ORDER_ID}")
    assert result.status == 200
    assert all(p["productOrderId"] == PRODUCT_ORDER_ID for p in result.body)
    assert len(result.body) == 1


def test_orchestration__read__fields_allow_list() -> None:
    """TMF630 attribute selection: a known attribute projects; an unknown
    attribute is a TMF 400 (never silently ignored, never in SQL text)."""
    result = call("GET", f"{_flow()}?fields=id,state")
    assert result.status == 200
    # Identity fields are always present under fields= (m-0900 lesson).
    assert set(result.body.keys()) <= {"id", "href", "@type", "state", "generation"}
    assert result.body["id"] == PLAN_ID
    # An unknown attribute is rejected.
    result = call("GET", f"{_flow()}?fields=bogusAttribute")
    _assert_tmf_error(result, 400)


# ---------------------------------------------------------------------------
# Requirement: Orchestration commands ... (400 — closed payloads, TM-ORCH-08;
# required Idempotency-Key + gateway replay)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "key_field"),
    [
        (TRIGGER, {"serviceOrderId": SERVICE_ORDER_ID}, "serviceOrderId"),
        (f"{_flow()}/amendment", {"revisionRef": "rev-2"}, "revisionRef"),
        (f"{_flow()}/cancellation", {"cancellationRef": "cancel-1"}, "cancellationRef"),
        (f"{_task()}/actions", {"action": "retry"}, "action"),
    ],
)
def test_orchestration__command__missing_idempotency_key_is_400(
    path, body, key_field
) -> None:
    """AGENTS.md §8.2: every command requires Idempotency-Key; absent → 400
    MissingIdempotencyKey (TMF-shaped), no state change."""
    result = call("POST", path, json_body=body)  # no Idempotency-Key header
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


@pytest.mark.parametrize(
    ("path", "extra_key"),
    [
        (TRIGGER, "state"),
        (TRIGGER, "id"),
        (f"{_flow()}/amendment", "state"),
        (f"{_flow()}/cancellation", "state"),
        (f"{_task()}/actions", "state"),
        (f"{_task()}/actions", "itemId"),
    ],
)
def test_orchestration__command__mass_assignment_is_400_naming_the_key(
    path, extra_key
) -> None:
    """TM-ORCH-08: every command body is a closed schema
    (additionalProperties: false). A server-managed key or any key outside the
    allowlist is a TMF 400 **naming the key**, and nothing is stored."""
    base = {
        TRIGGER: {"serviceOrderId": SERVICE_ORDER_ID},
        f"{_flow()}/amendment": {"revisionRef": "rev-2"},
        f"{_flow()}/cancellation": {"cancellationRef": "cancel-1"},
        f"{_task()}/actions": {"action": "retry"},
    }[path]
    body = {**base, extra_key: "evil"}
    result = call("POST", path, headers={"Idempotency-Key": "k-ma"}, json_body=body)
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InvalidInput"
    assert extra_key in (result.body.get("message") or "")


def test_orchestration__command__malformed_json_is_400() -> None:
    """A body that is not valid JSON is a client error (TMF 400), never a 500."""
    result = call(
        "POST",
        TRIGGER,
        headers={"Idempotency-Key": "k-bad"},
        raw_body="{not json",
    )
    _assert_tmf_error(result, 400)


def test_orchestration__command__invalid_action_is_400() -> None:
    """The fallout-action enum is closed: an action outside
    retry/skip/compensate/cancel is a TMF 400."""
    seed_fallout_state(dsql())
    result = _act(action="teleport", key="k-bad-action")
    _assert_tmf_error(result, 400)


# ---------------------------------------------------------------------------
# Requirement: An orchestration plan is built from decomposition and patterns
# (sync trigger — build / duplicate / original result)
# ---------------------------------------------------------------------------


def test_orchestration__trigger__builds_and_returns_the_plan() -> None:
    """Scenario: Plan is built and persisted (sync entry): a trigger for a
    service order with no plan builds it — three items wired in dependency
    order, pattern version + PONR recorded — and returns the plan."""
    # Remove the seeded plan so the trigger builds a fresh one.
    dsql().tables["orchestration_plan"] = []
    dsql().tables["orchestration_plan_item"] = []
    _clear_outbox()
    result = _trigger(key="k-build")
    assert result.status == 200, result.body
    body = result.body
    assert body["@type"] == "ProcessFlow"
    assert body["state"] == "active"
    assert body["serviceOrderId"] == SERVICE_ORDER_ID
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["generation"] == 1
    # The dependency graph is served by the by-id read (the trigger returns
    # the plan; the graph is the retrieve view — spec scenario "Read plan by id
    # returns the graph").
    graph = call("GET", _flow(body["id"]))
    assert graph.status == 200
    jobs = graph.body["job"]
    assert len(jobs) == 3
    by_step = {j["stepId"]: j for j in jobs}
    assert by_step["activate-security"]["ponr"] is True
    assert by_step["activate-security"]["patternVersion"] == 1
    # Exactly one OrchestrationPlanCreateEvent published.
    create_events = [
        row
        for row in _outbox_rows()
        if row["payload"]["type"] == "galaxy.orchestration.OrchestrationPlanCreateEvent"
    ]
    assert len(create_events) == 1
    assert create_events[0]["payload"]["subject"] == body["id"]
    assert create_events[0]["payload"]["orderid"] == PRODUCT_ORDER_ID


def test_orchestration__trigger__duplicate_returns_the_original() -> None:
    """Scenario: Synchronous trigger returns the original result: a plan
    already exists for so-1 → the original plan is returned, no second plan is
    created and no further event published."""
    before_plans = _plan_count()
    _clear_outbox()
    result = _trigger(key="k-dup")
    assert result.status == 200
    assert result.body["id"] == PLAN_ID  # the original, not a new one
    assert _plan_count() == before_plans  # no second plan
    create_events = [
        row
        for row in _outbox_rows()
        if row["payload"]["type"] == "galaxy.orchestration.OrchestrationPlanCreateEvent"
    ]
    assert len(create_events) == 0  # no further event published


def test_orchestration__trigger__unknown_service_order_is_404() -> None:
    """A trigger citing a service order that does not exist is a TMF 404."""
    result = _trigger(
        service_order_id="b1c2d3e4-0000-4000-8000-0000000000ff", key="k-404"
    )
    _assert_tmf_error(result, 404)


def test_orchestration__trigger__idempotency_replay_returns_the_original() -> None:
    """AGENTS.md §8.2: a re-submitted trigger with the same Idempotency-Key
    returns the original result (the gateway replays it) — no second plan."""
    dsql().tables["orchestration_plan"] = []
    dsql().tables["orchestration_plan_item"] = []
    _clear_outbox()
    first = _trigger(key="k-replay")
    assert first.status == 200
    second = _trigger(key="k-replay")
    assert second.status == 200
    assert second.body["id"] == first.body["id"]
    assert _plan_count() == 1


# ---------------------------------------------------------------------------
# Requirement: Amendments diff against the running plan
# ---------------------------------------------------------------------------


def test_orchestration__amendment__unchanged_order_applies_and_increments_generation() -> (
    None
):
    """Scenario: Sync and async entries share one result (the applied leg): an
    amendment for an unchanged order is applied — the generation increments and
    the plan is returned."""
    _clear_outbox()
    result = _amend(revision_ref="rev-2", key="k-apply")
    assert result.status == 200, result.body
    assert result.body["generation"] == 2  # incremented from 1
    assert result.body["state"] == "active"
    # The auditable diff is stored.
    revisions = dsql().tables.get("orchestration_plan_revision", [])
    assert len(revisions) == 1
    assert revisions[0]["revision_ref"] == "rev-2"


def test_orchestration__amendment__duplicate_revision_changes_nothing() -> None:
    """Scenario: Duplicate revision notification changes nothing: the same
    revision ref re-submitted returns the original result — the generation and
    items are unchanged and no further event is published."""
    _amend(revision_ref="rev-2", key="k-first")
    gen_after_first = dsql().tables["orchestration_plan"][0]["generation"]
    _clear_outbox()
    result = _amend(revision_ref="rev-2", key="k-second")
    assert result.status == 200
    assert result.body["generation"] == gen_after_first  # unchanged
    revisions = dsql().tables.get("orchestration_plan_revision", [])
    assert len(revisions) == 1  # not diffed twice
    assert len(_outbox_rows()) == 0  # no further event published


def test_orchestration__amendment__cancelled_plan_is_409() -> None:
    """A plan in a state that cannot accept an amendment (cancelled) is a
    TMF 409 StateConflict, and nothing is published."""
    dsql().tables["orchestration_plan"][0]["state"] = "cancelled"
    _clear_outbox()
    result = _amend(key="k-conflict")
    _assert_tmf_error(result, 409)
    assert result.body["reason"] == "StateConflict"
    assert len(_outbox_rows()) == 0


# ---------------------------------------------------------------------------
# Requirement: Cancellation stops the plan
# ---------------------------------------------------------------------------


def test_orchestration__cancellation__stops_the_plan() -> None:
    """Scenario: Cancellation mid-flight (sync entry): the plan moves to
    cancelling, pending items are cancelled and the plan is traceable to the
    cancellation ref."""
    _clear_outbox()
    result = _cancel(ref="cancel-req-1", key="k-cancel")
    assert result.status == 200, result.body
    assert result.body["state"] in {"cancelling", "cancelled"}
    assert result.body["cancellationRef"] == "cancel-req-1"
    # Pending items are cancelled.
    pending = [
        row
        for row in dsql().tables["orchestration_plan_item"]
        if row["state"] == "pending"
    ]
    assert len(pending) == 0


def test_orchestration__cancellation__duplicate_changes_nothing() -> None:
    """Scenario: Duplicate cancellation changes nothing: the same cancellation
    ref re-submitted re-enters idempotently — nothing changes, nothing is
    published."""
    _cancel(ref="cancel-req-1", key="k-first")
    state_after_first = dsql().tables["orchestration_plan"][0]["state"]
    _clear_outbox()
    result = _cancel(ref="cancel-req-1", key="k-second")
    assert result.status == 200
    assert dsql().tables["orchestration_plan"][0]["state"] == state_after_first
    assert len(_outbox_rows()) == 0


# ---------------------------------------------------------------------------
# Requirement: Order state is rolled up ... (hold freezes progress)
# ---------------------------------------------------------------------------


def test_orchestration__hold__freezes_progress() -> None:
    """Scenario: A hold freezes progress: hold moves the plan active → hold."""
    result = _hold(key="k-hold")
    assert result.status == 200
    assert result.body["state"] == "hold"
    assert dsql().tables["orchestration_plan"][0]["state"] == "hold"


def test_orchestration__unhold__releases_the_hold() -> None:
    """unhold moves the plan hold → active."""
    _hold(key="k-hold")
    result = _unhold(key="k-unhold")
    assert result.status == 200
    assert result.body["state"] == "active"


def test_orchestration__hold__on_a_completed_plan_is_409() -> None:
    """A hold on a plan that is not active is a TMF 409 StateConflict."""
    dsql().tables["orchestration_plan"][0]["state"] = "completed"
    result = _hold(key="k-hold-completed")
    _assert_tmf_error(result, 409)


# ---------------------------------------------------------------------------
# Requirement: Failed items become fallout with human actions
# ---------------------------------------------------------------------------


def test_orchestration__fallout__operator_retries_a_fallout_item() -> None:
    """Scenario: Operator retries a fallout item: the item re-runs from its
    failed step (attempt incremented, state back to running), the task is
    resolved and an event is published."""
    seed_fallout_state(dsql())
    _clear_outbox()
    result = _act(action="retry", key="k-retry")
    assert result.status == 200, result.body
    assert result.body["state"] == "resolved"
    assert result.body["lastAction"] == "retry"
    item = next(
        row
        for row in dsql().tables["orchestration_plan_item"]
        if row["id"] == ITEM_C_ID
    )
    assert item["state"] == "running"
    assert item["attempt"] == 2  # incremented
    # An item state-change event is published.
    state_events = [
        row
        for row in _outbox_rows()
        if row["payload"]["type"] == "galaxy.orchestration.PlanItemStateChangeEvent"
    ]
    assert len(state_events) == 1


def test_orchestration__fallout__operator_skips_a_fallout_item() -> None:
    """Scenario: Operator skips a fallout item: the item is marked skipped,
    the task resolved and an event published."""
    seed_fallout_state(dsql())
    _clear_outbox()
    result = _act(action="skip", key="k-skip")
    assert result.status == 200, result.body
    assert result.body["state"] == "resolved"
    assert result.body["lastAction"] == "skip"
    item = next(
        row
        for row in dsql().tables["orchestration_plan_item"]
        if row["id"] == ITEM_C_ID
    )
    assert item["state"] == "skipped"


def test_orchestration__fallout__duplicate_action_returns_the_original() -> None:
    """Scenario: Duplicate fallout action returns the original result: a retry
    with Idempotency-Key key-1 re-submitted with key-1 returns the original
    result and the item is not restarted twice."""
    seed_fallout_state(dsql())
    first = _act(action="retry", key="key-1")
    assert first.status == 200
    attempt_after_first = next(
        row
        for row in dsql().tables["orchestration_plan_item"]
        if row["id"] == ITEM_C_ID
    )["attempt"]
    second = _act(action="retry", key="key-1")
    assert second.status == 200
    attempt_after_second = next(
        row
        for row in dsql().tables["orchestration_plan_item"]
        if row["id"] == ITEM_C_ID
    )["attempt"]
    assert attempt_after_second == attempt_after_first  # not restarted twice


def test_orchestration__fallout__unknown_task_is_404() -> None:
    """Scenario: Action on an unknown fallout task is rejected: 404 with a
    TMF-shaped body whose code and reason are non-empty."""
    result = _act(task_id="00000000-0000-4000-8000-0000000000ff", key="k-unknown")
    _assert_tmf_error(result, 404)


def test_orchestration__fallout__action_on_a_non_fallout_item_is_409() -> None:
    """The action requires the item to be in fallout: an open task whose item
    is not in fallout is a TMF 409 StateConflict."""
    # Seed a task but leave the item pending.
    dsql().seed(
        "orchestration_fallout_task",
        [
            {
                "id": TASK_ID,
                "plan_id": PLAN_ID,
                "item_id": ITEM_C_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "state": "open",
                "failure_reason": "stale",
                "failure_code": None,
                "attempts": 1,
                "payload": {},
                "last_action": None,
                "action_comment": None,
                "resolved_at": None,
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )
    result = _act(action="retry", key="k-stale")
    _assert_tmf_error(result, 409)


# ---------------------------------------------------------------------------
# Requirement: Status comes from event-fed projections (order status read)
# ---------------------------------------------------------------------------


def test_orchestration__order_status__served_from_the_projection() -> None:
    """Scenario: Status reflects events, not execution queries: the order
    status is served from the projection (the seeded roll-up row)."""
    result = call("GET", f"{ORDER_STATUS}/{PRODUCT_ORDER_ID}")
    assert result.status == 200
    body = result.body
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["planId"] == PLAN_ID
    assert body["state"] == "active"
    assert body["itemsTotal"] == 3


def test_orchestration__order_status__unknown_order_is_404() -> None:
    result = call("GET", f"{ORDER_STATUS}/a1b2c3d4-0000-4000-8000-0000000000ff")
    _assert_tmf_error(result, 404)


# ---------------------------------------------------------------------------
# Downstream unavailability (503 — upstream / catalog)
# ---------------------------------------------------------------------------


def test_orchestration__trigger__upstream_unavailable_is_503() -> None:
    """A service-ordering outage during plan building is a TMF 503
    (the delivered client maps a transport failure to
    ``DOWNSTREAM_UNAVAILABLE``), and no plan is stored."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    set_upstream(raises=TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE))
    dsql().tables["orchestration_plan"] = []
    dsql().tables["orchestration_plan_item"] = []
    before = _plan_count()
    result = _trigger(key="k-503")
    _assert_tmf_error(result, 503)
    assert _plan_count() == before


def test_orchestration__trigger__catalog_unavailable_is_500_contained() -> None:
    """An unexpected catalog failure is a **contained** 500 (TMF Error shape,
    no exception text)."""
    set_catalog(raises=RuntimeError("catalog exploded"))
    result = _trigger(key="k-500")
    _assert_tmf_error(result, 500)
    # The body carries no exception text.
    assert "exploded" not in str(result.body)


# ---------------------------------------------------------------------------
# bind-plan-items-to-their-site — contract shapes of the site-bearing fields
# ---------------------------------------------------------------------------

_CONTRACT = (
    Path(__file__).resolve().parents[2] / "contracts" / "openapi" / "orchestration.yaml"
)


def test_orchestration__site_id_shape__job_site_id_conforms_to_the_contract() -> None:
    """The conformance suite validates the Job schema; this pins the siteId
    shape on a real job read: ``siteId`` present for an item that recorded one
    (nullable in the contract, not required), absent for an item without one."""
    result = call("GET", _job(ITEM_ID))
    assert result.status == 200, result.body
    assert result.body["siteId"] == "site-a"

    doc = yaml.safe_load(_CONTRACT.read_text())
    job_schema = doc["components"]["schemas"]["Job"]
    assert job_schema["properties"]["siteId"]["type"] == ["string", "null"]
    assert "siteId" not in job_schema.get("required", [])

    # An item stored without a site omits the attribute entirely (R3.3).
    for row in dsql().tables["orchestration_plan_item"]:
        if row["id"] == ITEM_ID:
            row["site_id"] = None
    without = call("GET", _job(ITEM_ID))
    assert without.status == 200, without.body
    assert "siteId" not in without.body


def test_orchestration__site_id_shape__manual_task_site_id_conforms_to_the_contract() -> (
    None
):
    """The conformance suite validates the ManualTask schema; this pins the
    siteId shape on a real manual-task read: ``siteId`` present when copied
    from the item (nullable in the contract, not required) and absent when the
    item has none."""
    seed_manual_task(dsql(), site_id="site-a")
    got = call("GET", f"{BASE}/manualTask/{MANUAL_TASK_ID}")
    assert got.status == 200, got.body
    assert got.body["siteId"] == "site-a"

    doc = yaml.safe_load(_CONTRACT.read_text())
    task_schema = doc["components"]["schemas"]["ManualTask"]
    assert task_schema["properties"]["siteId"]["type"] == ["string", "null"]
    assert "siteId" not in task_schema.get("required", [])

    for row in dsql().tables["orchestration_manual_task"]:
        if row["id"] == MANUAL_TASK_ID:
            row["site_id"] = None
    without = call("GET", f"{BASE}/manualTask/{MANUAL_TASK_ID}")
    assert without.status == 200, without.body
    assert "siteId" not in without.body


def test_orchestration__plan_read__omits_the_optional_process_flow_specification() -> (
    None
):
    """The plan read returns the plan's attributes and its embedded job graph
    and carries no ``processFlowSpecification`` — an optional contract
    attribute, absent in the delivered read."""
    result = call("GET", _flow())
    assert result.status == 200, result.body
    assert result.body["state"] == "active"
    assert result.body["job"]
    assert "processFlowSpecification" not in result.body

    doc = yaml.safe_load(_CONTRACT.read_text())
    plan_schema = doc["components"]["schemas"]["ProcessFlow"]
    assert "processFlowSpecification" in plan_schema["properties"]
    assert "processFlowSpecification" not in plan_schema.get("required", [])
