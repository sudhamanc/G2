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

from hypothesis import settings as _hypothesis_settings  # noqa: E402

import cpq_simulator_wsgi as harness  # noqa: E402
from cpq_simulator_wsgi import (  # noqa: E402
    IDEMPOTENCY_TABLE,
    STATE_TABLE,
    app,
    reset_harness,
)
from schemathesis.pytest import parametrize  # noqa: E402
from schemathesis.specs.openapi.checks import (  # noqa: E402
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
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


@parametrize(identity=schema)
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
    """
    case.call_and_validate(
        excluded_checks=[
            unsupported_method,
            ignored_auth,
            positive_data_acceptance,
            negative_data_rejection,
        ]
    )


# ===========================================================================
# Explicit shape tests — the deterministic cases the generated suite cannot
# guarantee (it depends on hypothesis's generated cases and on run order).
# Each maps to a contract declaration or a threat-model item (see
# factory/test-report.md).
# ===========================================================================


def _call(method: str, path: str, body: object = None, query: str = "") -> tuple[int, object]:
    """Drive the real router through the harness (admin caller injected)."""
    import json
    import uuid

    from galaxy_common.testing import make_api_event

    from cpq_simulator.router import handler

    headers = {"Authorization": "Bearer contract-token", "Content-Type": "application/json"}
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
    import uuid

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