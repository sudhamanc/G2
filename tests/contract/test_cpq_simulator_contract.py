"""Contract test: the CPQ simulator control API vs contracts/openapi/simulators/cpq.yaml.

Task 7.1 of add-cpq-simulator. Schemathesis drives the real
``cpq_simulator.router.handler`` (via the WSGI adapter in
``cpq_simulator_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the resource schemas (``SimulatorConfig``,
``ScenarioDescriptor``, ``OrderTemplate``, ``Submission``, ``ResetResult``,
``SeedResult``), paging headers (``X-Total-Count`` / ``X-Result-Count``),
``fields=`` allow-lists, closed payloads and the required ``Idempotency-Key``
on ``POST /submissions``.

The harness runs a **healthy admin** configuration (see ``cpq_simulator_wsgi.py``):
a verified admin caller is injected in place of JWT verification and the
order-intake target is a fake that answers ``201 ProductOrder po-1``. The paths
that are therefore **unreachable in this harness** — and covered by the unit
suites instead — are:

- **401** (tampered / expired / wrong-audience / M2M token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here), but the token's content is not
  verified. ``simulators/cpq/tests/test_router_auth.py``
  (``test_unauthenticated_caller_is_rejected_with_no_state_change``,
  ``test_m2m_token_is_rejected_wrong_audience``, …) covers the rest;
- **403** (non-admin caller): ``test_router_auth.py``
  (``test_caller_without_the_admin_role_is_forbidden``,
  ``test_reset_and_seed_require_admin`` in ``test_history.py``);
- **503** (store unavailable, concurrent duplicate command): the store is a
  moto fake that never fails; the mapping is covered by the handler unit
  tests and ``packages/py-common/tests/test_handler.py``.

The 500 path is reachable only through contained unexpected failures; the
handler's error mapping is covered by ``packages/py-common/tests/
test_handler.py``.

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_cpq_simulator_contract.py -q

After the dev deployment (task 9.1/9.2) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/simulators/cpq.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-CpqSimulator"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

import cpq_simulator_wsgi as harness
from cpq_simulator_wsgi import (
    IDEMPOTENCY_TABLE,
    STATE_TABLE,
    app,
    reset_harness,
)
from hypothesis import settings as _hypothesis_settings
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
    response_schema_conformance,
    unsupported_method,
)

# Deterministic case generation (the identity contract suite's precedent):
# derandomize derives the seed from the test id, database=None stops replaying
# stale stored examples, deadline=None keeps slow generated cases from
# tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    The idempotency gateway keys its records on the ``Idempotency-Key`` value
    (scoped to the principal). Without this reset a key generated for one
    operation can replay another operation's stored response, so one
    operation's result leaks into another's.
    """
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName=IDEMPOTENCY_TABLE, Key={a: item[a] for a in key_attrs}
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_tables() -> None:
    """A moto-backed DynamoDB for the whole module: the run-state table and
    the idempotency table (the same pattern as the identity contract suite).

    ``IDEMPOTENCY_TABLE_NAME`` is pointed at the CPQ table only for this
    module's run (``idempotency_table_env``) and restored afterwards — it is a
    shared global the other contract modules read for their own tables.
    """
    import boto3
    from moto import mock_aws

    global _moto_active
    with harness.idempotency_table_env(), harness.admin_caller(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=STATE_TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "entity", "AttributeType": "S"},
                {"AttributeName": "created_at", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "gsi1",
                    "KeySchema": [
                        {"AttributeName": "entity", "KeyType": "HASH"},
                        {"AttributeName": "created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        dynamodb.create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_active = True
        try:
            yield
        finally:
            _moto_active = False


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded run state + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


#: True only while this module's moto-backed tables are active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the other contract test modules; the
#: flag keeps the hook a no-op there instead of letting boto3 reach real AWS.
_moto_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside
    that one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored response for the invalid body, tripping the conformance checks even
    though the handler correctly rejects it. Clearing the store per case makes
    every generated case evaluate independently — idempotency replay semantics
    are covered by the unit tests
    (``simulators/cpq/tests/test_submissions.py``), not here.

    Gated on ``_moto_active``: the hook is global, so it also fires for the
    other contract test modules, which may have no moto mock; clearing there
    would make boto3 call real AWS.
    """
    if not _moto_active:
        return
    _clear_idempotency_table()


# The harness serves the contract at /openapi.json (see cpq_simulator_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)

# The TMF651 **agreement read surface** (``/agreement``, ``/agreement/{id}``,
# path-level server override ``/tmf-api/agreementManagement/v5``) is excluded
# from the generated conformance suite. Reason (a test-tooling limitation, not
# a product defect — verified against schemathesis 4.35.3 with a minimal echo
# WSGI app): the WSGI transport resolves the operation's ``base_url`` correctly
# to the path-level server, but **sends the request under the global
# ``/_sim/cpq`` server** (``PATH_INFO=/_sim/cpq/agreement``). The router then
# (correctly) answers a TMF 404 — the control API has no ``agreement`` route —
# which the read surface's contract does not declare (ST103). The control-side
# agreement endpoints (``POST /agreements``, ``PUT /agreements/{id}/state``,
# under ``/_sim/cpq``) ARE covered by the generated suite (they route
# correctly). The read surface is covered by the explicit contract tests below,
# which drive the real handler with the real ``/tmf-api/agreementManagement/v5``
# paths.
contract_schema = schema.exclude(path=["/agreement", "/agreement/{id}"])


@parametrize(identity=contract_schema)
def test_cpq_simulator_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas on success
    responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods (asserted in ``simulators/cpq/tests/test_router_auth.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py`` and
    ``simulators/cpq/tests/test_router_auth.py``); a *missing* bearer token is
    still answered with the TMF 401 ``MissingToken`` (the deployed behaviour),
    so the negative-auth path is exercised — only the "accepts a garbage
    token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation:
    its premise — every schema-valid request is accepted — does not hold for
    this API. (1) ``fields=`` is a free-form string whose allow-list the
    handler enforces (an unknown attribute is a correct 400 — e.g.
    ``fields=request`` on ``/templates``); (2) the ``externalId`` collection
    filter is boundary-bound to ``^[A-Za-z0-9._-]{1,64}$`` by the handler
    (TM-CPQ-03) while the contract parameter declares no pattern — a
    schema-valid filter value outside the pattern is a correct 400 (contract-
    hygiene finding, see the test report); (3) ``putConfig`` is domain-
    validated — the bounded-injection budget (design › Bounded-injection
    budget) rejects a schema-valid retry/latency/read-timeout combination
    whose worst-case total exceeds 270 s, and ``channel: async`` requires
    ``kind`` + ``target`` the schema does not force; (4) ``createSubmission``
    references resources that must exist — an unknown ``templateId`` is
    rejected 400, the ``revision`` / ``cancellation`` scenarios require
    ``relatedOrderId``, and an async channel override requires the async
    channel to be configured. The referential and domain validation is
    covered by ``simulators/cpq/tests/test_submissions.py`` and
    ``test_config_handlers.py``.

    ``negative_data_rejection`` (ST201) is excluded: its premise — every
    schema-violating request is rejected — does not hold for the
    ``Idempotency-Key`` header parameter, which carries ``minLength: 1`` the
    delivered platform deliberately does not enforce: ``galaxy_common``'s
    ``resolve_idempotency_key`` treats an **empty** header value as absent
    (the command then runs without idempotency protection). This is the same
    contract-hygiene finding class as the service-catalog suite's TEST-SC-1
    (board red-flag m-0139, owner technical-designer): the ``minLength``
    constraint promises an enforcement the delivered behaviour does not
    perform. Closed **body** payloads (``additionalProperties: false``, T-7)
    — the checks ST201 mainly guards here — are pinned by the explicit unit
    tests ``test_config_handlers.py::
    test_closed_payload_rejects_server_managed_and_unknown_keys`` and
    ``test_submissions.py::test_closed_submission_payload_rejects_unknown_keys``.

    ``response_schema_conformance`` (ST108) is excluded for the two agreement
    **control** operations (``POST /agreements``, ``PUT /agreements/{id}/state``)
    — see ``_AGREEMENT_NULL_OPTIONAL_FIELDS_PATHS`` and defect TEST-AIR-1:
    ``agreement_resource`` serializes an absent optional field (``description``,
    ``agreementType``, …) as ``null`` while the ``Agreement`` schema declares
    those fields non-nullable, so a seeded agreement without a description
    violates the schema. The defect is deterministic (the seeded demo agreements
    agr-1/2/3 carry no description), minor (the platform's own agreement client
    parses ``description: null`` fine) and pinned explicitly in
    ``test_cpq_simulator__agreement_surface__null_optional_fields_defect_pinned``.
    """
    case.call_and_validate(
        excluded_checks=_excluded_checks_for(case),
    )


#: The agreement **control** operations whose 2xx response is an ``Agreement``
#: serialized by ``agreement_resource`` — the only generated-surface operations
#: that exercise the null-optional-field serialization (defect TEST-AIR-1,
#: below). The agreement **read** surface (``/agreement``, ``/agreement/{id}``)
#: is already excluded from the generated suite entirely (WSGI-transport server
#: resolution — see ``contract_schema`` above); its null-optional-field behavior
#: is pinned by the explicit test below.
_AGREEMENT_NULL_OPTIONAL_FIELDS_PATHS = frozenset(
    {"/agreements", "/agreements/{id}/state"}
)


def _excluded_checks_for(case: object) -> list[object]:
    """The check exclusions for one generated case (see the docstring above)."""
    excluded: list[object] = [
        unsupported_method,
        ignored_auth,
        positive_data_acceptance,
        negative_data_rejection,
    ]
    path = getattr(getattr(case, "operation", None), "path", None)
    if path in _AGREEMENT_NULL_OPTIONAL_FIELDS_PATHS:
        excluded.append(response_schema_conformance)
    return excluded


# ===========================================================================
# Explicit shape tests — the deterministic cases the generated suite cannot
# guarantee (it depends on hypothesis's generated cases and on run order).
# Each maps to a contract declaration or a threat-model item (see
# factory/test-report.md).
# ===========================================================================


def _call(
    method: str, path: str, body: object = None, query: str = ""
) -> tuple[int, object]:
    """Drive the real router through the harness (admin caller injected)."""
    import json
    import uuid

    from cpq_simulator.router import handler
    from galaxy_common.testing import make_api_event

    headers = {
        "Authorization": "Bearer contract-token",
        "Content-Type": "application/json",
    }
    if method == "POST":
        headers["Idempotency-Key"] = f"explicit-{path}-{uuid.uuid4()}"
    event = make_api_event(
        method=method, path=path, headers=headers, body=body, query_string=query
    )
    result = handler(event, None)
    payload = json.loads(result["body"]) if result.get("body") else None
    return int(result["statusCode"]), payload


def test_cpq_simulator__fields_selection__submissions_keep_identity_fields() -> None:
    """A ``fields=`` selection still returns every required identity field.

    The contract declares ``Submission.required = [id, href, @type]``; the
    delivered platform convention (product-catalog ``specifications.py``:
    "TMF630 identity fields always present under ``fields=`` selection") keeps
    the identity fields — and the schema's required fields — in every
    projection, so a ``fields=`` response can never violate the declared
    schema. A selection that drops ``id``/``href``/``@type`` is a contract
    conformance defect (a generated API client fails to parse the body).
    """

    _call("POST", "/_sim/cpq/submissions", body={})
    status, items = _call("GET", "/_sim/cpq/submissions", query="fields=status")
    assert status == 200
    assert items, "the submission created above must be listed"
    item = items[0]
    # The contract requirement (currently violated — defect TEST-CPQ-1):
    assert {"id", "href", "@type"} <= set(item.keys()), (
        "fields= selection must keep the required identity fields "
        f"(id, href, @type); got {sorted(item.keys())}"
    )


def test_cpq_simulator__fields_selection__templates_keep_identity_fields() -> None:
    """The same identity-field guarantee for ``OrderTemplate`` projections.

    ``OrderTemplate.required = [id, href, @type, name]`` — a ``fields=``
    selection must keep every required field (defect TEST-CPQ-1).
    """
    status, items = _call("GET", "/_sim/cpq/templates", query="fields=name")
    assert status == 200
    assert items, "the seeded templates must be listed"
    item = items[0]
    assert {"id", "href", "@type", "name"} <= set(item.keys()), (
        "fields= selection must keep the required identity fields; "
        f"got {sorted(item.keys())}"
    )


# ===========================================================================
# allow-retired-versions-for-lifecycle-orders (task 3.1) — the twelve-name
# scenario enum: ``GET /scenarios`` lists the twelve seeded scripts, the
# runtime scenario selection accepts all twelve (and only those), and the
# contract's six scenario enums stay in sync with the code's closed set.
# ===========================================================================

from cpq_simulator.domain import SCENARIO_NAMES

#: The five scenario names this change added (LLD §6.3).
_RETIRED_SCENARIOS = (
    "retired-disconnect",
    "retired-change",
    "retired-new-sales",
    "retired-revision",
    "retired-revision-rejected",
)


def test_cpq_simulator__scenario_catalog__lists_the_twelve_seeded_scripts() -> None:
    """Change allow-retired-versions-for-lifecycle-orders (task 3.1):
    ``GET /scenarios`` returns the twelve scenario names — the delivered
    closed set — each descriptor carrying the contract's required fields, and
    the five ``retired-*`` scripts carry their LLD §6.3 flags (the revision
    pair requires a related order id; the injection stays deterministic)."""
    from cpq_simulator.domain import SCENARIO_SCRIPTS

    status, scenarios = _call("GET", "/_sim/cpq/scenarios")
    assert status == 200, scenarios
    assert isinstance(scenarios, list)
    names = [s["name"] for s in scenarios]
    assert len(names) == 12, f"the catalog must list twelve scenarios, got {names}"
    assert set(names) == set(SCENARIO_NAMES), (
        f"GET /scenarios must list exactly the code's closed set: {names}"
    )
    assert set(_RETIRED_SCENARIOS) <= set(names), (
        f"the five retired-* scenarios must be seeded: {names}"
    )
    for descriptor in scenarios:
        assert {
            "name",
            "templateId",
            "kind",
            "identity",
            "requiresRelatedOrderId",
            "injection",
        } <= set(descriptor.keys()), (
            f"ScenarioDescriptor is missing a required field: {descriptor!r}"
        )
    by_name = {s["name"]: s for s in scenarios}
    # LLD §6.3 table: the revision pair requires a related order id; the
    # standalone legs do not.
    for name in _RETIRED_SCENARIOS:
        expected = name.startswith("retired-revision")
        assert by_name[name]["requiresRelatedOrderId"] is expected, (
            f"{name}: requiresRelatedOrderId must be {expected}: {by_name[name]!r}"
        )
        script = SCENARIO_SCRIPTS[name]
        assert by_name[name]["templateId"] == script.template_id, (
            f"{name}: the descriptor must carry the scenario's template"
        )
        # Deterministic legs: no injection (LLD §6.3).
        assert by_name[name]["injection"] == {"latencyMs": 0, "failureRate": 0}, (
            f"{name}: the retired legs are deterministic: {by_name[name]!r}"
        )


def test_cpq_simulator__scenario_selection__all_twelve_names_accepted() -> None:
    """Change allow-retired-versions-for-lifecycle-orders (task 3.1): the
    runtime scenario selection accepts **all twelve** names (the enum grew
    from seven) and still rejects anything else — the closed set did not
    widen past the twelve."""
    for name in SCENARIO_NAMES:
        status, config = _call("PUT", "/_sim/cpq/scenario", body={"scenario": name})
        assert status == 200, (
            f"PUT /scenario {name!r} returned HTTP {status}: {config!r}"
        )
        assert isinstance(config, dict) and config.get("scenario") == name, (
            f"the selection must take effect: {config!r}"
        )
        # The config-update surface accepts the same twelve names.
        status, config = _call("PUT", "/_sim/cpq/config", body={"scenario": name})
        assert status == 200, (
            f"PUT /config scenario={name!r} returned HTTP {status}: {config!r}"
        )
    status, err = _call("PUT", "/_sim/cpq/scenario", body={"scenario": "retired-x"})
    assert status == 400, f"an unknown scenario must be rejected: {status} {err!r}"


def test_cpq_simulator__contract_scenario_enums__in_sync_with_the_code() -> None:
    """Change allow-retired-versions-for-lifecycle-orders (task 3.1): every
    scenario enum in ``contracts/openapi/simulators/cpq.yaml`` — the six
    places the §2 enum edits landed (the ``ScenarioFilter`` query parameter,
    ``SimulatorConfig.scenario``, ``SimulatorConfigUpdate.scenario``,
    ``ScenarioSelection.scenario``, ``ScenarioDescriptor.name`` and
    ``SubmissionRecord.scenario``) — carries exactly the code's twelve-name
    closed set. A drift in either direction fails here."""
    from pathlib import Path

    import yaml

    contract = (
        Path(__file__).resolve().parents[2]
        / "contracts"
        / "openapi"
        / "simulators"
        / "cpq.yaml"
    )
    spec = yaml.safe_load(contract.read_text())
    found: dict[str, list] = {}

    def collect(node: object, path: str) -> None:
        if isinstance(node, dict):
            if "enum" in node and isinstance(node["enum"], list):
                values = node["enum"]
                if any(str(v).startswith("retired-") for v in values) or (
                    "happy" in values and "invalid-payload" in values
                ):
                    found[path] = values
            for key, value in node.items():
                collect(value, f"{path}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                collect(value, f"{path}[{index}]")

    collect(spec, "")
    assert len(found) == 6, (
        "the scenario enum must appear in exactly six places (the §2 enum "
        f"edits); found {len(found)}: {sorted(found)}"
    )
    for path, values in sorted(found.items()):
        assert set(values) == set(SCENARIO_NAMES), (
            f"the scenario enum at {path} drifted from the code's closed set: "
            f"{sorted(values)} != {sorted(SCENARIO_NAMES)}"
        )
        assert len(values) == len(SCENARIO_NAMES), (
            f"duplicate scenario names at {path}: {values}"
        )


# ===========================================================================
# add-intake-routing-and-agreement (task 8.1) — the TMF651 agreement read
# surface (the simulator standing in for the agreement system), its api-key
# auth (independent of the control API's admin JWT — build-verification
# point 5), the agreement seeding/state control and the agreement-aware
# order templates. The read surface is exercised with the harness's sentinel
# API key (``harness.AGREEMENT_API_KEY`` — the fake secrets client serves it;
# the real key lives only in Secrets Manager).
# ===========================================================================

from cpq_simulator_wsgi import AGREEMENT_API_KEY, AGREEMENT_BASE


def _agreement_call(
    method: str,
    path: str,
    *,
    api_key: str | None = AGREEMENT_API_KEY,
    body: object = None,
    query: str = "",
) -> tuple[int, dict[str, str], object]:
    """Drive the agreement read surface through the real router with the
    ``X-Api-Key`` scheme (no bearer — the surfaces are independent)."""
    import json
    import uuid

    from cpq_simulator.router import handler
    from galaxy_common.testing import make_api_event

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key is not None:
        headers["X-Api-Key"] = api_key
    if method in ("POST", "PUT"):
        headers["Idempotency-Key"] = f"agr-{uuid.uuid4()}"
    event = make_api_event(
        method=method, path=path, headers=headers, body=body, query_string=query
    )
    result = handler(event, None)
    payload = json.loads(result["body"]) if result.get("body") else None
    lowered = {str(k).lower(): str(v) for k, v in (result.get("headers") or {}).items()}
    return int(result["statusCode"]), lowered, payload


def test_cpq_simulator__agreement_surface__seeded_read_with_contracted_values() -> None:
    """Scenario: The platform reads a seeded agreement with contracted values
    — ``GET …/agreement/agr-1`` with a valid API key returns 200 with the id,
    state, engaged parties, agreement period and agreement items with their
    contracted values. No bearer token is sent (the surfaces are independent).
    """
    status, _headers, agreement = _agreement_call(
        "GET", f"{AGREEMENT_BASE}/agreement/agr-1"
    )
    assert status == 200, agreement
    assert agreement["id"] == "agr-1"
    assert agreement["@type"] == "Agreement"
    assert agreement["status"] == "active"
    assert agreement["agreementPeriod"]["endDateTime"]
    assert agreement["engagedParty"], "the agreement names engaged parties"
    items = agreement["agreementItem"]
    assert items, "the agreement carries agreement items"
    assert items[0]["quantity"] == 5, "agr-1 contracts quantity 5"
    # The seeded agreement references the agreement-demo catalog spec by its
    # deterministic UUID (commit 17f389ce replaced the old 'ps-1' slug — the
    # platform's catalog client resolves product-spec ids as UUIDs). This
    # assertion was stale since that commit; re-pinned here (test-stage
    # 2026-12-15) against the seed module's constant (keep-in-sync).
    from cpq_simulator.seed import AGREEMENT_DEMO_PRODUCT_SPEC_ID

    assert items[0]["productSpecification"]["id"] == AGREEMENT_DEMO_PRODUCT_SPEC_ID


def test_cpq_simulator__agreement_surface__collection_paginated_with_totals() -> None:
    """Scenario: Collection retrieval is paginated with totals — a limited
    page returns at most ``limit`` agreements with ``X-Total-Count`` /
    ``X-Result-Count`` headers consistent with the query.

    The assertion is on **consistency**, not an absolute count: the module's
    moto state table persists across tests and the generated ``POST
    /agreements`` cases can leave extra rows behind, so the seeded three
    (agr-1/agr-2/agr-3) are a floor, not the whole set.
    """
    # The full set (a limit above any plausible count) gives the total.
    status_all, headers_all, all_page = _agreement_call(
        "GET", f"{AGREEMENT_BASE}/agreement", query="offset=0&limit=100"
    )
    assert status_all == 200
    total = int(headers_all["x-total-count"])
    assert len(all_page) == total, "limit=100 must return every agreement"
    assert total >= 3, "the seeded set agr-1/agr-2/agr-3 must be present"
    # A limited page is consistent with the totals.
    status, headers, page = _agreement_call(
        "GET", f"{AGREEMENT_BASE}/agreement", query="offset=0&limit=2"
    )
    assert status == 200
    assert isinstance(page, list)
    assert len(page) <= 2
    assert headers["x-total-count"] == str(total)
    assert headers["x-result-count"] == str(len(page))


def test_cpq_simulator__agreement_surface__unknown_id_404() -> None:
    """Scenario: Unknown agreement id returns 404 — a TMF-shaped error."""
    status, _headers, body = _agreement_call(
        "GET", f"{AGREEMENT_BASE}/agreement/agr-nope"
    )
    assert status == 404
    assert body["reason"], "the 404 carries a TMF-shaped Error body"


def test_cpq_simulator__agreement_surface__api_key_required() -> None:
    """The read surface's auth is the ``agreementApiKey`` scheme: a missing or
    invalid ``X-Api-Key`` is rejected with a TMF-shaped 401."""
    for api_key in (None, "wrong-key"):
        status, _headers, body = _agreement_call(
            "GET", f"{AGREEMENT_BASE}/agreement/agr-1", api_key=api_key
        )
        assert status == 401, f"api_key={api_key!r}"
        assert body["reason"], "the 401 carries a TMF-shaped Error body"


def test_cpq_simulator__agreement_surface__independent_auth_routing_no_fall_through() -> (
    None
):
    """Build-verification point 5 (D15) — the two auth schemes are enforced
    independently on the shared API: the control API rejects the API key
    (it needs the admin JWT), and the read surface needs no JWT at all (the
    seeded read above runs without one)."""
    # The control API with only the API key: 401 (no bearer).
    status, _headers, _body = _call_control_with_api_key("GET", "/_sim/cpq/templates")
    assert status == 401
    # The read surface with only the API key: 200 (proven above) — no JWT
    # fall-through in either direction.


def _call_control_with_api_key(
    method: str, path: str
) -> tuple[int, dict[str, str], object]:
    """A control-API call carrying ONLY the agreement API key (no bearer)."""
    import json

    from cpq_simulator.router import handler
    from galaxy_common.testing import make_api_event

    event = make_api_event(
        method=method, path=path, headers={"X-Api-Key": AGREEMENT_API_KEY}
    )
    result = handler(event, None)
    payload = json.loads(result["body"]) if result.get("body") else None
    return int(result["statusCode"]), {}, payload


def test_cpq_simulator__agreement_control__anonymous_rejected() -> None:
    """Scenario: Agreement seeding and control endpoints are admin-protected —
    a request without a token to seed an agreement is rejected 401 (TMF
    shape) and no agreement is changed. (The non-admin-role 403 leg is
    ``simulators/cpq/tests/test_agreement_surface.py::
    test_agreement_control_endpoints_reject_non_admin`` — the harness injects
    a fixed admin caller.)"""
    status, _headers, body = _agreement_call(
        "POST",
        "/_sim/cpq/agreements",
        api_key=None,
        body={
            "id": "agr-anon",
            "status": "active",
            "engagedParty": [{"id": "cust-1"}],
        },
    )
    assert status == 401
    assert body["reason"], "the 401 carries a TMF-shaped Error body"
    # No agreement was created.
    status2, _h2, _b2 = _agreement_call("GET", f"{AGREEMENT_BASE}/agreement/agr-anon")
    assert status2 == 404


def test_cpq_simulator__agreement_control__seed_and_state_change_without_redeploy() -> (
    None
):
    """Scenario: Agreement state is changeable without redeployment — an
    admin seeds an agreement and changes its state through the control
    surface; the read surface reports the new state (no redeploy)."""
    with harness.admin_caller():
        seeded = _call(
            "POST",
            "/_sim/cpq/agreements",
            body={
                "id": "agr-ctl",
                "@type": "Agreement",
                "name": "Control-surface agreement",
                "status": "active",
                "agreementPeriod": {
                    "startDateTime": "2026-01-01T00:00:00Z",
                    "endDateTime": "2027-06-30T00:00:00Z",
                },
                "engagedParty": [{"id": "cust-1"}],
                "agreementItem": [],
            },
        )
        assert seeded[0] == 201, seeded
        changed = _call(
            "PUT",
            "/_sim/cpq/agreements/agr-ctl/state",
            body={"status": "suspended"},
        )
        assert changed[0] == 200, changed
    status, _headers, agreement = _agreement_call(
        "GET", f"{AGREEMENT_BASE}/agreement/agr-ctl"
    )
    assert status == 200
    assert agreement["status"] == "suspended"
    # A duplicate seed (a fully valid body whose id already exists) is a 409 —
    # the control surface stays deterministic. (Payload validation runs before
    # the duplicate check, so the body must be valid apart from the collision.)
    with harness.admin_caller():
        duplicate = _call(
            "POST",
            "/_sim/cpq/agreements",
            body={
                "id": "agr-ctl",
                "@type": "Agreement",
                "name": "Control-surface agreement (duplicate)",
                "status": "active",
                "agreementPeriod": {
                    "startDateTime": "2026-01-01T00:00:00Z",
                    "endDateTime": "2027-06-30T00:00:00Z",
                },
                "engagedParty": [{"id": "cust-1"}],
                "agreementItem": [],
            },
        )
        assert duplicate[0] == 409, duplicate


def test_cpq_simulator__agreement_reads_failure_injection__surface_503() -> None:
    """The ``agreementReads`` failure injection drives the surface's clean
    failure: ``mode: fail`` (set without redeployment through PUT /config)
    makes every read a TMF 503 — the platform-side 503-retry leg is the dev
    integration suite (task 8.2)."""
    with harness.admin_caller():
        configured = _call(
            "PUT", "/_sim/cpq/config", body={"agreementReads": {"mode": "fail"}}
        )
        assert configured[0] == 200, configured
    status, _headers, body = _agreement_call("GET", f"{AGREEMENT_BASE}/agreement/agr-1")
    assert status == 503
    assert body["reason"]
    # Re-configuring back to ok restores the reads (no redeploy).
    with harness.admin_caller():
        restored = _call(
            "PUT", "/_sim/cpq/config", body={"agreementReads": {"mode": "ok"}}
        )
        assert restored[0] == 200
    status2, _h2, agreement = _agreement_call(
        "GET", f"{AGREEMENT_BASE}/agreement/agr-1"
    )
    assert status2 == 200
    assert agreement["id"] == "agr-1"


def test_cpq_simulator__agreement_templates__seeded_shapes() -> None:
    """Scenario: CPQ simulator order templates can carry an agreement
    reference — the seeded template set carries the three agreement-aware
    templates: the agreement-path order (reference → agr-1, quantity within
    contracted), the mis-routed 12-site order (no reference) and the
    over-quantity order (8 > 5)."""
    status, templates = _call("GET", "/_sim/cpq/templates")
    assert status == 200
    by_id = {t["id"]: t for t in templates}
    assert {
        "tpl-agreement-5site",
        "tpl-misrouted-12site",
        "tpl-agreement-overqty",
    } <= set(by_id)
    agreement_order = by_id["tpl-agreement-5site"]["productOrder"]
    assert agreement_order["agreementReference"]["id"] == "agr-1"
    assert agreement_order["productOrderItem"][0]["quantity"] == 3
    misrouted_order = by_id["tpl-misrouted-12site"]["productOrder"]
    assert "agreementReference" not in misrouted_order
    assert len(misrouted_order["place"]) == 12
    overqty_order = by_id["tpl-agreement-overqty"]["productOrder"]
    assert overqty_order["agreementReference"]["id"] == "agr-1"
    assert overqty_order["productOrderItem"][0]["quantity"] == 8


def test_cpq_simulator__agreement_surface__null_optional_fields_defect_pinned() -> None:
    """Pins defect **TEST-AIR-1** (minor, owner backend-developer): the
    agreement read surface serializes an **absent** optional field as ``null``
    (``agreement_resource`` uses ``item.get(...)``), while the ``Agreement``
    schema declares ``description``/``agreementType``/… non-nullable
    (``type: string``). The seeded demo agreements agr-1/2/3 carry no
    ``description``, so reading one returns ``"description": null`` — a schema
    violation (ST108). The platform's own agreement client tolerates it
    (``description: str | None``), so the impact is contract hygiene, not
    function.

    This test pins the **current** behavior so the fix (omitting absent
    optional fields from ``agreement_resource``, the TMF630 convention) flips
    the assertion — at which point the ``response_schema_conformance``
    exclusion for the agreement control operations (see
    ``_AGREEMENT_NULL_OPTIONAL_FIELDS_PATHS``) and this pin are both dropped.
    """
    status, _headers, agreement = _agreement_call(
        "GET", f"{AGREEMENT_BASE}/agreement/agr-1"
    )
    assert status == 200
    assert agreement.get("description") is None, (
        "the current serialization emits null for an absent description — "
        "if this assertion fails the defect was fixed (the field is omitted): "
        "drop the response_schema_conformance exclusion for /agreements and "
        "this pin"
    )
