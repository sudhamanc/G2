"""Contract test: the integration-hub API vs contracts/openapi/integration-hub.yaml.

Task 8.1 of add-integration-hub. Schemathesis drives the real
``integration_hub.router.handler`` (via the WSGI adapter in
``integration_hub_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``IntegrationSystem`` / ``Mapping`` /
``OpenApiDescription`` / ``InvokeResult`` / ``PollResult`` /
``CallbackResponse`` resource schemas, the TMF630 conventions
(``offset``/``limit`` paging with ``X-Total-Count`` / ``X-Result-Count``,
``fields=`` selection, ``application/merge-patch+json``, ``Idempotency-Key``
on the five creation commands) and the closed create/PATCH payloads
(``additionalProperties: false`` — TM-IH-25).

The harness runs a **healthy integration-engineer** configuration (see
``integration_hub_wsgi.py``): a verified integrationEngineer caller is
injected in place of JWT verification and the policy client returns ``ALLOW``
by default. The paths that are therefore **unreachable in this harness** — and
covered by the unit suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing or empty* bearer token with the TMF 401 ``MissingToken``
  (the deployed behaviour, exercised here and in the explicit shape test
  below), but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/integration-hub/tests/test_router.py``
  (``test_unauthenticated_management_is_rejected``) covers the router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the F-01 read-gate leg (the
  customerProjectManager denied reads too) is asserted here in ``seeded``
  mode and in ``tests/security/test_integration_hub_security.py``;
- the **seam's target-call legs** (the transport reaching a real target):
  the contract module keeps ``/invoke`` at the no-network business outcomes
  (unknown system/operation → ``200 {failed}`` envelopes); the full
  target-call legs are the integration suite
  (``tests/integration/test_integration_hub_local.py``, task 8.3).

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/
503), the closed create/PATCH payloads (TM-IH-25 mass-assignment keys → 400),
the required ``Idempotency-Key`` on the five creation commands, the paging
headers, ``fields=``, the seam's 200-envelope-for-every-business-outcome rule
(D4), the callback receiver's declared statuses and the TMF ``Error`` shapes.
Each maps to a spec-delta scenario or a threat-model mitigation (see
factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py -q

After the dev deployment (task 10.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/integration-hub.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-IntegrationHub"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import os

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from integration_hub_wsgi import (
    ADMIN_CALLER,
    M2M_CALLER,
    PM_CALLER,
    app,
    call,
    dsql,
    idempotency_table_env,
    install_aws,
    reset_harness,
    seed_caller,
    seed_system,
    set_caller,
    set_policy,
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

BASE = "/tmf-api/integrationHubManagement/v5"
SYSTEMS = f"{BASE}/integrationSystem"
MAPPINGS = f"{BASE}/mapping"
OPENAPIS = f"{BASE}/openApiDescription"
TEST_CALL = f"{BASE}/testCall"


def _system(id_: str) -> str:
    return f"{SYSTEMS}/{id_}"


def _mapping(id_: str) -> str:
    return f"{MAPPINGS}/{id_}"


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
def _moto_aws() -> None:
    """The moto-backed AWS data planes for the whole module.

    Creates the correlation + rate-limit + idempotency DynamoDB tables and the
    S3 OpenAPI bucket (``install_aws`` wires them into the hub's seams) and
    points ``IDEMPOTENCY_TABLE_NAME`` at the hub table. The table name is
    module-private (``galaxy-idempotency-ih-contract``, the harness constant)
    and isolated from the other harnesses'; the env var is restored on
    teardown so the other contract modules keep their own configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2")  # warm the mock
        install_aws()
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded DSQL + an empty idempotency table before every test.

    Each parametrized test is one operation; giving it a clean inventory and
    an empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order. The seam's ``hub_caller`` row is
    seeded so the generated ``/invoke`` cases reach the pipeline (the 200
    envelope path) instead of stopping at the caller gate.
    """
    reset_harness()
    seed_caller(dsql(), client_id="engineer-contract-sub", component="contract-test")
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _hub_caller_injection() -> None:
    """Scope the hub's caller injection to this module's tests (m-0200).

    Every contract harness replaces the global ``galaxy_common.handler`` /
    ``galaxy_common.auth`` ``authenticate`` and the **last-imported** one wins
    process-wide, so in a combined ``pytest tests/contract`` run this module's
    tests could execute under another component's caller fake (the wrong
    principal reaches the hub_caller gate / the Cedar decision). This fixture
    re-applies the hub injection for each test and restores the previous one
    afterwards, so the suite neither depends on import order nor leaks its fake
    into the other modules' runs.
    """
    from integration_hub_wsgi import caller_injection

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
    stored 201 for the invalid body, tripping ST201 even though the handler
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


# The harness serves the contract at /openapi.json (see integration_hub_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(integration_hub=schema)
def test_integration_hub_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``IntegrationSystem``, ``Mapping``, ``OpenApiDescription``,
    ``InvokeResult``, ``PollResult``, ``CallbackResponse``) on success
    responses — including the paging headers (``X-Total-Count`` /
    ``X-Result-Count``), the ``Location`` header on create and the closed
    create/PATCH payloads (``additionalProperties: false`` — TM-IH-25: a
    generated unknown key must be answered with a declared status, never
    silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/integration-hub/tests/test_router.py``
    ``test_unknown_routes_get_a_tmf_404``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing or empty*
    bearer token is still answered with the TMF 401 ``MissingToken`` (the
    deployed behaviour, asserted explicitly below), so the negative-auth path
    is exercised — only the "accepts a garbage token" heuristic is unreachable
    here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation:
    its premise — every schema-valid request is accepted — does not hold for
    this API. (1) The item operations take a generated ``{id}`` that references
    no seeded entry, and the handler correctly answers a TMF 404; (2) the
    create payload is closed and domain-validated — a schema-valid body can
    still carry an off-pattern queue destination, an off-host tokenUrl, an
    inline secret value or a baseUrl the SSRF guard blocks, which the handler
    correctly rejects; (3) the seam's generated invoke body references no
    seeded system (a correct ``200 {failed, unknown-system}`` envelope). The
    referential and domain validation is covered by the explicit tests below
    and ``services/integration-hub/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# ===========================================================================
# Explicit shape tests — the deterministic cases the generated suite cannot
# guarantee (every error status, TM-IH-25, idempotency, paging, fields=, the
# seam envelope rule, the callback receiver). Each maps to a spec-delta
# scenario or a threat-model mitigation (see factory/test-report.md).
# ===========================================================================


def _assert_tmf_error(result, status: int) -> None:
    """The TMF ``Error`` shape: declared status, non-empty ``code``/``reason``."""
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _system_body(
    id_: str = "cosmos", *, secret_reference: bool = False, **overrides: object
) -> dict:
    """A valid create payload.

    ``secret_reference=False`` (the default) builds an entry with **no secret
    ARN** (``auth: none`` + an ``oauth-bearer`` callback pinned to the
    registered host) — a contract-valid entry that does not carry a
    ``secretArn``, so its response is not blocked by the py-common idempotency
    secret guard (see defect IH-01 in factory/test-report.md). The
    secret-reference legs (the canonical contract example) are the dedicated
    ``secret_reference=True`` tests below (IH-01 fixed — they assert the
    201/200 behaviour).
    """
    if secret_reference:
        callback: dict[str, object] = {
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": (
                "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
                f"galaxy/dev/integration-hub/registry/{id_}/callback-hmac-AbCdEf"
            ),
        }
        auth: dict[str, object] = {"type": "none"}
    else:
        callback = {
            "mode": "webhook",
            "verification": "oauth-bearer",
            "tokenUrl": "https://cosmos-sim.test/oauth/introspect",
        }
        auth = {"type": "none"}
    body: dict[str, object] = {
        "id": id_,
        "name": "Cosmos",
        "kind": "fulfillment",
        "mode": "simulator",
        "baseUrl": "https://cosmos-sim.test",
        "auth": auth,
        "callback": callback,
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        "retry": {
            "maxAttempts": 5,
            "initialInterval": "PT2S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT5M",
        },
        "rateLimit": {"requestsPerSecond": 10, "burst": 20},
        "operations": [
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
            }
        ],
        "health": {"path": "/health", "intervalMinutes": 5},
    }
    body.update(overrides)
    return body


def _create_system(id_: str = "cosmos", **overrides: object):
    return call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": f"create-{id_}"},
        json_body=_system_body(id_, **overrides),
    )


# -- 401: unauthenticated management is rejected -----------------------------


def test_integration_hub__unauthenticated__401_tmf_shape_no_entry() -> None:
    """Scenario: Unauthenticated management is rejected."""
    result = call(
        "POST",
        SYSTEMS,
        headers={"Authorization": "", "Idempotency-Key": "key-no-token"},
        json_body=_system_body("ghost"),
    )
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "MissingToken"
    # No entry was created.
    assert call("GET", SYSTEMS).status == 200
    listed = call("GET", SYSTEMS).body
    assert listed is not None and listed.get("integrationSystem") == []


def test_integration_hub__unauthenticated_seam__401() -> None:
    """The seam's 401 leg (missing bearer)."""
    _assert_tmf_error(call("POST", "/invoke", headers={"Authorization": ""}), 401)
    _assert_tmf_error(call("POST", "/poll", headers={"Authorization": ""}), 401)


# -- 403 / 503: the fail-closed Cedar gate (F-01) -----------------------------


def test_integration_hub__policy_deny__403_on_command_and_read() -> None:
    """A caller without the action is forbidden — commands AND reads (F-01)."""
    set_policy(mode="deny")
    _assert_tmf_error(
        call(
            "POST",
            SYSTEMS,
            headers={"Idempotency-Key": "deny-1"},
            json_body=_system_body("denied"),
        ),
        403,
    )
    _assert_tmf_error(call("GET", SYSTEMS), 403)
    _assert_tmf_error(call("GET", MAPPINGS), 403)


def test_integration_hub__pm_caller__denied_reads_too_seeded_cedar() -> None:
    """Scenario: A caller without the integration-engineer role is forbidden.

    F-01 in the seeded-Cedar mode: the customerProjectManager is denied every
    hub action — **reads included** (the registry exposes internal topology).
    """
    set_policy(mode="seeded")
    set_caller(PM_CALLER)
    try:
        _assert_tmf_error(call("GET", SYSTEMS), 403)
        _assert_tmf_error(call("GET", _system("cosmos")), 403)
        _assert_tmf_error(call("GET", _system("cosmos/versions")), 403)
        _assert_tmf_error(call("GET", MAPPINGS), 403)
        _assert_tmf_error(call("GET", _mapping("map-1")), 403)
        _assert_tmf_error(call("GET", f"{OPENAPIS}?systemId=cosmos"), 403)
        _assert_tmf_error(
            call("GET", f"{OPENAPIS}/00000000-0000-4000-8000-000000000001/content"), 403
        )
        # And the commands too.
        _assert_tmf_error(
            call(
                "POST",
                SYSTEMS,
                headers={"Idempotency-Key": "pm-1"},
                json_body=_system_body("pm-created"),
            ),
            403,
        )
    finally:
        set_caller(ADMIN_CALLER)
        set_policy(mode="allow")


def test_integration_hub__policy_unavailable__503_fail_closed() -> None:
    """The policy service unavailable fails closed 503 (reads included)."""
    set_policy(mode="unavailable")
    try:
        result = call("GET", SYSTEMS)
        _assert_tmf_error(result, 503)
        assert result.body.get("reason") == "PolicyServiceUnavailable"
    finally:
        set_policy(mode="allow")


# -- 404 / 409 ----------------------------------------------------------------


def test_integration_hub__unknown_entry__404_tmf_shape() -> None:
    """Scenario: Reading an unknown registry entry returns a TMF 404."""
    _assert_tmf_error(call("GET", _system("sys-does-not-exist")), 404)
    _assert_tmf_error(
        call(
            "PATCH",
            _system("sys-does-not-exist"),
            json_body={"name": "x"},
            content_type="application/merge-patch+json",
        ),
        404,
    )
    _assert_tmf_error(call("DELETE", _system("sys-does-not-exist")), 404)


def test_integration_hub__duplicate_id__409_state_conflict() -> None:
    """An id that already exists (live) is a 409 StateConflict."""
    created = _create_system("dup")
    assert created.status == 201, created.body
    again = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-dup-2"},
        json_body=_system_body("dup"),
    )
    _assert_tmf_error(again, 409)
    assert again.body.get("reason") == "StateConflict"


# -- 400: the save-time validation battery ------------------------------------


def test_integration_hub__invalid_enum__400_naming_field() -> None:
    """Scenario: An entry with an invalid enum is rejected."""
    result = _create_system("enum-bad", kind="telepathy")
    _assert_tmf_error(result, 400)
    assert "kind" in str(result.body.get("message", ""))
    result = _create_system(
        "enum-bad2",
        operations=[
            {
                "name": "op",
                "method": "POST",
                "path": "/x",
                "completion": "teleport",
            }
        ],
    )
    _assert_tmf_error(result, 400)


def test_integration_hub__invalid_registration_no_base_url__400() -> None:
    """Scenario: Invalid registration payload is rejected."""
    body = _system_body("no-base")
    del body["baseUrl"]
    result = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "no-base-1"},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert call("GET", _system("no-base")).status == 404


def test_integration_hub__http_base_url__400_ssrf_blocked() -> None:
    """Scenario: Plain http endpoint is rejected (SSRF guard, save time)."""
    result = _create_system("http-bad", baseUrl="http://cosmos-sim.test")
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") in ("InvalidInput", "SsrfBlocked")


def test_integration_hub__inline_secret__400() -> None:
    """Scenario: An entry carrying a raw secret value is rejected."""
    result = _create_system(
        "inline-secret",
        auth={
            "type": "oauth2-client-credentials",
            "tokenUrl": "https://cosmos-sim.test/oauth/token",
            "secretArn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/inline-secret/oauth2-AbCdEf",
            "clientSecret": "INLINE-SECRET-VALUE",
        },
    )
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "InlineSecretValue"
    assert "INLINE-SECRET-VALUE" not in str(result.body)


def test_integration_hub__secret_arn_outside_namespace__400() -> None:
    """The secret ARN must live in the hub-managed namespace (F-01 carry)."""
    result = _create_system(
        "ns-bad",
        auth={
            "type": "oauth2-client-credentials",
            "tokenUrl": "https://cosmos-sim.test/oauth/token",
            "secretArn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:some-other-namespace/oauth2",
        },
    )
    _assert_tmf_error(result, 400)


def test_integration_hub__off_host_token_url__400() -> None:
    """F-04: the token endpoint is pinned to the registered host."""
    result = _create_system(
        "token-offhost",
        auth={
            "type": "oauth2-client-credentials",
            "tokenUrl": "https://evil.example.com/oauth/token",
            "secretArn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/token-offhost/oauth2-AbCdEf",
        },
    )
    _assert_tmf_error(result, 400)
    assert "tokenUrl" in str(result.body.get("message", ""))


def test_integration_hub__off_pattern_queue_destination__400() -> None:
    """F-02: off-pattern queue destinations are rejected at save."""
    sqs_url = {
        "queue": {
            "type": "sqs",
            "destination": "https://sqs.us-east-2.amazonaws.com/123456789012/whatever",
        },
        "operations": [
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.messageId",
            }
        ],
    }
    result = _create_system("queue-url", **sqs_url)
    _assert_tmf_error(result, 400)
    assert "queue.destination" in str(result.body.get("message", ""))

    foreign_account = {
        "queue": {
            "type": "sqs",
            "destination": "arn:aws:sqs:us-east-2:999999999999:galaxy-foreign",
        },
        "operations": [
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.messageId",
            }
        ],
    }
    _assert_tmf_error(_create_system("queue-foreign", **foreign_account), 400)

    foreign_bus = {
        "queue": {
            "type": "eventbridge",
            "destination": "other-bus",
            "detailType": "galaxy.hub.dispatch",
        },
        "operations": [
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.eventId",
            }
        ],
    }
    _assert_tmf_error(_create_system("queue-bus", **foreign_bus), 400)


def test_integration_hub__invalid_mapping_expression__400() -> None:
    """Scenario: An invalid mapping expression is rejected."""
    created = _create_system("map-host")
    assert created.status == 201, created.body
    result = call(
        "POST",
        MAPPINGS,
        headers={"Idempotency-Key": "map-bad-1"},
        json_body={
            "id": "map-bad",
            "systemId": "map-host",
            "direction": "request",
            "expression": "$.[",
        },
    )
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "InvalidMappingExpression"


# -- Defect IH-02 (major): a malformed JSONata expression can leak a raw ------
# -- KeyError as a 500 instead of a 400 ---------------------------------------
#
# FIXED (commit 0f4c301): ``compile_expression`` / ``evaluate_expression``
# now broaden the compile-boundary except — every parse-time error (including
# the jsonata parser's raw ``KeyError`` for ``!`` / ``~~~``) is an
# ``InvalidMappingExpressionError`` → 400, never a 500. The strict-xfail was
# removed and this test now asserts the fixed behaviour. See
# factory/test-report.md defect IH-02 and board m-0350.


@pytest.mark.parametrize("expression", ["!", "~~~"])
def test_integration_hub__malformed_jsonata_expression__400_not_500(
    expression: str,
) -> None:
    """A malformed JSONata expression is a 400, never a 500."""
    created = _create_system("jsonata-host")
    assert created.status == 201, created.body
    result = call(
        "POST",
        MAPPINGS,
        headers={"Idempotency-Key": f"jsonata-{expression}"},
        json_body={
            "id": "jsonata-bad",
            "systemId": "jsonata-host",
            "direction": "request",
            "expression": expression,
        },
    )
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "InvalidMappingExpression"


def test_integration_hub__oversize_openapi_upload__400_before_parse() -> None:
    """F-05: an oversize upload is rejected before parsing."""
    created = _create_system("upload-host")
    assert created.status == 201, created.body
    result = call(
        "POST",
        OPENAPIS,
        headers={"Idempotency-Key": "upload-big-1"},
        json_body={
            "systemId": "upload-host",
            "format": "json",
            "content": "x" * (1048576 + 1),
        },
    )
    _assert_tmf_error(result, 400)


def test_integration_hub__invalid_openapi_description__400() -> None:
    """Scenario: an upload that is not a valid OpenAPI description is 400."""
    created = _create_system("upload-host2")
    assert created.status == 201, created.body
    result = call(
        "POST",
        OPENAPIS,
        headers={"Idempotency-Key": "upload-bad-1"},
        json_body={
            "systemId": "upload-host2",
            "format": "json",
            "content": '{"notOpenApi": true}',
        },
    )
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "InvalidOpenApiDescription"


# -- TM-IH-25: the closed create/PATCH payloads -------------------------------


@pytest.mark.parametrize("key", ["version", "healthStatus", "id", "href", "@type"])
def test_integration_hub__patch_mass_assignment__400_naming(key: str) -> None:
    """TM-IH-25: read-only keys are outside the closed PATCH allow-list."""
    created = _create_system("patch-host")
    assert created.status == 201, created.body
    result = call(
        "PATCH",
        _system("patch-host"),
        json_body={key: "whatever"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)
    assert key in str(result.body.get("message", ""))


def test_integration_hub__create_unknown_key__400() -> None:
    """The create payload is closed (additionalProperties: false)."""
    result = _create_system("closed-create", unexpectedKey=True)
    _assert_tmf_error(result, 400)


def test_integration_hub__patch_null_value__400() -> None:
    """``null`` is rejected (merge-patch semantics)."""
    created = _create_system("patch-null")
    assert created.status == 201, created.body
    result = call(
        "PATCH",
        _system("patch-null"),
        json_body={"name": None},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)


# -- Idempotency-Key on the five creation commands ----------------------------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", SYSTEMS, _system_body("idem-1")),
        (
            "POST",
            MAPPINGS,
            {
                "id": "idem-map",
                "systemId": "idem-1",
                "direction": "request",
                "expression": "$",
            },
        ),
        ("POST", f"{MAPPINGS}/idem-map/versions", {"expression": "$"}),
        (
            "POST",
            OPENAPIS,
            {
                "systemId": "idem-1",
                "format": "json",
                "content": '{"openapi": "3.1.0", "paths": {}}',
            },
        ),
        ("POST", TEST_CALL, {"systemId": "idem-1", "operation": "activateService"}),
    ],
)
def test_integration_hub__missing_idempotency_key__400(
    method: str, path: str, body: dict
) -> None:
    """The five creation commands require an Idempotency-Key."""
    # Seed the referenced system so the failure under test is the missing key,
    # not a referential 400.
    _create_system("idem-1")
    result = call(method, path, json_body=body)
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "MissingIdempotencyKey"


def test_integration_hub__idempotency_replay_returns_original() -> None:
    """A duplicate key returns the original result and creates nothing."""
    first = _create_system("idem-replay")
    assert first.status == 201, first.body
    second = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-idem-replay"},
        json_body=_system_body("idem-replay"),
    )
    assert second.status == 201, second.body
    assert second.body == first.body
    # Exactly one entry exists.
    listed = call("GET", SYSTEMS)
    assert listed.body is not None
    assert len(listed.body["integrationSystem"]) == 1


# -- TMF630 conventions: paging, fields=, Location, merge-patch ---------------


def test_integration_hub__collection_is_paginated_with_totals() -> None:
    """Scenario: Collection retrieval is paginated with totals."""
    for index in range(3):
        created = _create_system(f"page-{index}")
        assert created.status == 201, created.body
    result = call("GET", f"{SYSTEMS}?offset=0&limit=2")
    assert result.status == 200
    assert result.headers.get("x-total-count") == "3"
    assert result.headers.get("x-result-count") == "2"
    assert len(result.body["integrationSystem"]) == 2
    page2 = call("GET", f"{SYSTEMS}?offset=2&limit=2")
    assert page2.headers.get("x-result-count") == "1"


def test_integration_hub__fields_selection() -> None:
    """TMF630 ``fields=``: top-level selection; identity fields always present."""
    created = _create_system("fields-host")
    assert created.status == 201, created.body
    result = call("GET", f"{_system('fields-host')}?fields=name,mode")
    assert result.status == 200
    body = result.body
    assert set(body) == {"id", "href", "@type", "name", "mode"}


# -- Defects IH-03 / IH-04 / IH-05 (minor): query-parameter filters are not ----
# -- validated against the contract's enums / bounds ---------------------------
#
# FIXED (commit 9c20c32): the router now validates the contract's enums
# (``_enum_param`` for kind/mode/status/direction), the ``limit`` maximum
# (``_int_param`` maximum=1000) and the ``systemId``/``id`` minLength (1,
# ``_min_length_param``) before the query — out-of-contract filters answer 400.
# The strict-xfails were removed and these tests now assert the fixed
# behaviour. See factory/test-report.md defects IH-03/IH-04/IH-05 and board
# m-0351.


@pytest.mark.parametrize(
    ("path", "query"),
    [
        (f"{SYSTEMS}", "kind=telepathy"),
        (f"{SYSTEMS}", "mode=quantum"),
        (MAPPINGS, "status=nope"),
        (MAPPINGS, "direction=sideways"),
    ],
)
def test_integration_hub__out_of_enum_filter__400(path: str, query: str) -> None:
    """An out-of-enum filter value is a 400, not a silent 200."""
    result = call("GET", f"{path}?{query}")
    _assert_tmf_error(result, 400)


def test_integration_hub__limit_above_maximum__400() -> None:
    """``limit`` above the contract maximum (1000) is a 400."""
    result = call("GET", f"{SYSTEMS}?limit=1001")
    _assert_tmf_error(result, 400)


def test_integration_hub__empty_system_id_filter__400() -> None:
    """An empty ``systemId`` filter (minLength 1) is a 400."""
    result = call("GET", f"{MAPPINGS}?systemId=")
    _assert_tmf_error(result, 400)


def test_integration_hub__create_returns_location_and_tmf_identity() -> None:
    """Scenario: Register a system — 201 with id/href/@type, no secret value."""
    result = _create_system("tmf-shape")
    assert result.status == 201, result.body
    assert result.headers.get("location", "").endswith("/integrationSystem/tmf-shape")
    body = result.body
    assert body["id"] == "tmf-shape"
    assert body["href"]
    assert body["@type"] == "IntegrationSystem"
    # The secret value is not present anywhere in the response (the entry
    # references secrets by ARN only).
    assert "secretValue" not in str(body)


# -- Defect IH-01 (blocker): a secret-reference create/patch is blocked by the
# -- py-common idempotency secret guard --------------------------------------
#
# FIXED (commit 490b7a4): py-common's ``assert_no_secrets`` now exempts
# well-formed AWS ARN strings from the ``secret=value`` pattern only (an ARN is
# a structural *reference*, the same structural exemption URLs already get for
# the bare-token pattern; the exemption is exact-string, so real secret values
# are still caught). A create/patch carrying a ``secretArn`` answers 201/200.
# The strict-xfails were removed and these tests now assert the fixed
# behaviour. See board m-0349 and factory/test-report.md defect IH-01.


def test_integration_hub__register_with_secret_reference__201() -> None:
    """Scenario: Register a system (OAuth2 + a secret reference) → 201."""
    result = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "secret-ref-1"},
        json_body=_system_body("secret-ref", secret_reference=True),
    )
    assert result.status == 201, result.body
    body = result.body
    assert body["id"] == "secret-ref"
    assert body["href"]
    assert body["@type"] == "IntegrationSystem"
    # The secret *reference* is present; the secret *value* is not.
    assert "callback-hmac-AbCdEf" in str(body.get("callback", {}))
    assert "secretValue" not in str(body)


def test_integration_hub__complete_entry_with_secret_reference__readable() -> None:
    """Scenario: A complete entry is created and readable (secret reference)."""
    created = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "complete-ref-1"},
        json_body=_system_body("complete-ref", secret_reference=True),
    )
    assert created.status == 201, created.body
    read = call("GET", _system("complete-ref"))
    assert read.status == 200, read.body
    body = read.body
    # Every declared field is readable, including the secret reference and the
    # operation's completion mode — with no secret value anywhere.
    assert body["callback"]["secretArn"].endswith("callback-hmac-AbCdEf")
    assert body["operations"][0]["completion"] == "callback"
    assert "secretValue" not in str(body)


def test_integration_hub__patch_merge_patched_content_type() -> None:
    """PATCH accepts application/merge-patch+json and writes a new version."""
    created = _create_system("patch-version")
    assert created.status == 201, created.body
    result = call(
        "PATCH",
        _system("patch-version"),
        json_body={"name": "Cosmos Live"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200, result.body
    assert result.body["version"] == 2
    versions = call("GET", f"{_system('patch-version')}/versions")
    assert versions.status == 200
    assert len(versions.body["integrationSystemVersion"]) == 2


# -- The seam: 200 envelope for every business outcome (D4) -------------------


def test_integration_hub__invoke_unknown_system__200_failed_envelope() -> None:
    """Scenario: an unknown systemId is a business outcome, never an HTTP error."""
    result = call(
        "POST",
        "/invoke",
        json_body={
            "systemId": "telepathy",
            "operation": "anything",
            "payload": {},
            "idempotencyKey": "seam-unknown-1",
            "correlationId": "corr-9",
        },
    )
    assert result.status == 200, result.body
    assert result.body["status"] == "failed"
    assert result.body["error"]["retryable"] is False
    assert result.body["error"]["code"] == "unknown-system"


def test_integration_hub__invoke_unregistered_caller__403() -> None:
    """An unregistered caller is 403 CallerNotRegistered (transport-level)."""
    set_caller(M2M_CALLER)
    try:
        result = call(
            "POST",
            "/invoke",
            json_body={
                "systemId": "cosmos",
                "operation": "activateService",
                "payload": {},
                "idempotencyKey": "seam-caller-1",
                "correlationId": "corr-9",
            },
        )
        _assert_tmf_error(result, 403)
        assert result.body.get("reason") == "CallerNotRegistered"
    finally:
        set_caller(ADMIN_CALLER)


def test_integration_hub__invoke_schema_violation__400() -> None:
    """A schema-violating invoke body is a transport-level 400."""
    result = call(
        "POST",
        "/invoke",
        json_body={"systemId": "cosmos"},  # missing required fields
    )
    _assert_tmf_error(result, 400)


def test_integration_hub__poll_unknown_system__200_failed_envelope() -> None:
    """The poll seam answers business outcomes as 200 envelopes too."""
    result = call(
        "POST",
        "/poll",
        json_body={
            "systemId": "telepathy",
            "operation": "anything",
            "externalRef": "act-1",
            "correlationId": "corr-9",
        },
    )
    assert result.status == 200, result.body
    assert result.body["status"] == "failed"
    assert result.body["error"]["code"] == "unknown-system"


# -- The callback receiver: declared statuses ---------------------------------


def test_integration_hub__callback_unknown_system__404() -> None:
    """Scenario: Callback for an unregistered system is rejected."""
    result = call(
        "POST",
        "/callbacks/telepathy",
        json_body={"activationId": "act-1", "state": "completed"},
    )
    _assert_tmf_error(result, 404)
    assert result.body.get("reason") == "NotFound"


def test_integration_hub__callback_unsigned__401() -> None:
    """Scenario: Unsigned callback is rejected."""
    seed_system(dsql(), system_id="cosmos", base_url="https://cosmos-sim.test")
    result = call(
        "POST",
        "/callbacks/cosmos",
        json_body={"activationId": "act-1", "state": "completed"},
    )
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "InvalidSignature"


def test_integration_hub__callback_unknown_ref__202_stored_for_audit() -> None:
    """Scenario: Unknown external reference is stored for audit (202)."""
    import hashlib
    import hmac
    import json
    import time

    secret_arn = (
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
        "galaxy/dev/integration-hub/registry/cosmos/callback-hmac-AbCdEf"
    )
    from integration_hub_wsgi import secrets_client

    secrets_client().secrets[secret_arn] = "cosmos-callback-secret"
    seed_system(
        dsql(),
        system_id="cosmos",
        base_url="https://cosmos-sim.test",
        callback={
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": secret_arn,
        },
    )
    payload = {"activationId": "act-unknown", "state": "completed"}
    raw = json.dumps(payload)
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"cosmos-callback-secret", f"{timestamp}.{raw}".encode(), hashlib.sha256
    ).hexdigest()
    result = call(
        "POST",
        "/callbacks/cosmos",
        headers={
            "X-Galaxy-Timestamp": timestamp,
            "X-Galaxy-Signature": signature,
        },
        raw_body=raw,
    )
    assert result.status == 202, result.body
    assert result.body == {"result": "stored-for-audit"}


# -- The test call: management semantics --------------------------------------


def test_integration_hub__test_call_unknown_system__404() -> None:
    """Scenario: the test call's unknown-system leg is the 404 (management)."""
    result = call(
        "POST",
        TEST_CALL,
        headers={"Idempotency-Key": "testcall-unknown-1"},
        json_body={"systemId": "telepathy", "operation": "anything"},
    )
    _assert_tmf_error(result, 404)


def test_integration_hub__test_call_idempotent_under_resubmission() -> None:
    """Scenario: Test call is idempotent under resubmission."""
    created = _create_system("testcall-host")
    assert created.status == 201, created.body
    body = {"systemId": "testcall-host", "operation": "activateService"}
    first = call("POST", TEST_CALL, headers={"Idempotency-Key": "tc-1"}, json_body=body)
    assert first.status == 200, first.body
    second = call(
        "POST", TEST_CALL, headers={"Idempotency-Key": "tc-1"}, json_body=body
    )
    assert second.status == 200, second.body
    assert second.body == first.body


# ===========================================================================
# add-intake-routing-and-agreement (task 8.1) — the agreement system kind,
# the operation pathParams save-time validation, and the invoke path-parameter
# substitution (ADR-0018). The invoke legs run through the real handler with
# the transport seam faked (the same seam the service's unit tests fake) —
# the recorded request URL is the observable behavior the spec asserts.
# ===========================================================================

import json as _json

from integration_hub import ssrf as hub_ssrf
from integration_hub import transports as hub_transports

#: The agreement read operation the registry entry declares (design ›
#: Integration): ``GET /tmf-api/agreementManagement/v5/agreement/{id}`` with
#: ``pathParams: {id: agreementId}`` — the shape
#: ``scripts/register-agreement-simulator.py`` seeds.
_GET_AGREEMENT_OP: dict[str, object] = {
    "name": "getAgreement",
    "method": "GET",
    "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
    "completion": "sync",
    "pathParams": {"id": "agreementId"},
}


class _FakePinnedClient:
    """A stand-in for the SSRF pinning client: records the request and
    returns a canned response (no network) — the service unit suite's
    ``FakeHttpClient`` shape."""

    def __init__(self, *, status: int = 200, body: object = None) -> None:
        self.status = status
        self.body = body if body is not None else {"id": "agr-1", "status": "active"}
        self.requests: list[dict[str, object]] = []

    def request(self, method: str, url: str, **kwargs: object) -> hub_ssrf.HttpResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        body = self.body
        return hub_ssrf.HttpResponse(
            status=self.status,
            headers={},
            body=_json.dumps(body).encode("utf-8")
            if not isinstance(body, bytes)
            else body,
        )


class _FixedTransport:
    """Wraps the fake http client as a RestTransport stand-in (the service
    unit suite's shape): forwards the idempotency + correlation headers and
    classifies the response like the real transport."""

    def __init__(self, fake: _FakePinnedClient) -> None:
        self._fake = fake
        self.name = "rest"

    def execute(
        self, req: hub_transports.TransportRequest
    ) -> hub_transports.TransportOutcome:
        headers = dict(req.headers)
        if req.idempotency_key:
            headers["Idempotency-Key"] = req.idempotency_key
        if req.correlation_id:
            headers["X-Correlation-Id"] = req.correlation_id
        response = self._fake.request(
            req.method, req.url, headers=headers, body=req.body
        )
        if not 200 <= response.status < 300:
            from integration_hub.domain import classify_http_status

            classified = classify_http_status(response.status)
            return hub_transports.TransportOutcome(
                status="failed", http_status=response.status, error=classified.error
            )
        return hub_transports.TransportOutcome(
            status="completed",
            http_status=response.status,
            body=_json.loads(response.body),
        )


def _seed_agreement_system(base_url: str = "https://agreement-sim.test") -> None:
    seed_system(
        dsql(),
        system_id="agreement-system",
        base_url=base_url,
        kind="agreement",
        operations=[dict(_GET_AGREEMENT_OP)],  # type: ignore[arg-type]
    )


def _invoke_agreement(agreement_id: object, *, key: str = "seam-agr-1"):
    return call(
        "POST",
        "/invoke",
        json_body={
            "systemId": "agreement-system",
            "operation": "getAgreement",
            "payload": {"agreementId": agreement_id},
            "idempotencyKey": key,
            "correlationId": "corr-agr",
        },
    )


# -- Scenario: An agreement-kind entry is created and filterable ------------


def test_integration_hub__agreement_kind_entry__created_and_filterable() -> None:
    """Scenario: An agreement-kind entry is created and filterable — an entry
    with kind ``agreement`` is created 201 and the ``kind=agreement`` filter
    returns only agreement-kind entries; the read carries every declared
    field (including the operation's pathParams and completion mode) with no
    secret value anywhere."""
    _create_system("fulfillment-other")
    created = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-agreement-system"},
        json_body=_system_body(
            "agreement-system",
            kind="agreement",
            name="Agreement system",
            operations=[dict(_GET_AGREEMENT_OP)],
        ),
    )
    assert created.status == 201, created.body
    filtered = call("GET", f"{SYSTEMS}?kind=agreement")
    assert filtered.status == 200
    entries = filtered.body["integrationSystem"]
    assert [e["id"] for e in entries] == ["agreement-system"]
    entry = entries[0]
    assert entry["kind"] == "agreement"
    operation = entry["operations"][0]
    assert operation["pathParams"] == {"id": "agreementId"}
    assert operation["completion"] == "sync"
    # No secret value anywhere in the read (the entry carries none).
    assert "secretValue" not in _json.dumps(entry)


# -- Scenario: An invalid path-parameter declaration is rejected at save time


def test_integration_hub__path_param_without_entry__400_naming_operation() -> None:
    """Scenario: An invalid path-parameter declaration is rejected at save
    time — a ``{name}`` placeholder with no matching pathParams entry is
    rejected 400 naming the offending operation; no entry is created."""
    body = _system_body(
        "agreement-bad",
        kind="agreement",
        operations=[
            {
                "name": "getAgreement",
                "method": "GET",
                "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
                "completion": "sync",
            }
        ],
    )
    result = call(
        "POST", SYSTEMS, headers={"Idempotency-Key": "create-agr-bad-1"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert "getAgreement" in str(result.body.get("message", ""))
    assert call("GET", f"{SYSTEMS}/agreement-bad").status == 404


def test_integration_hub__path_param_invalid_value__400_naming_operation() -> None:
    """A pathParams value that is not a non-empty payload field name is
    rejected at save time."""
    for bad_value in ("", 42, {"nested": True}):
        body = _system_body(
            "agreement-bad-value",
            kind="agreement",
            operations=[
                {
                    "name": "getAgreement",
                    "method": "GET",
                    "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
                    "completion": "sync",
                    "pathParams": {"id": bad_value},
                }
            ],
        )
        result = call(
            "POST",
            SYSTEMS,
            headers={"Idempotency-Key": f"create-agr-bad-value-{bad_value!r}"},
            json_body=body,
        )
        _assert_tmf_error(result, 400)
    assert call("GET", f"{SYSTEMS}/agreement-bad-value").status == 404


def test_integration_hub__orphan_path_param__400_naming_operation() -> None:
    """A pathParams entry with no placeholder in the path is rejected at save
    time."""
    body = _system_body(
        "agreement-orphan",
        kind="agreement",
        operations=[
            {
                "name": "getAgreement",
                "method": "GET",
                "path": "/tmf-api/agreementManagement/v5/agreement/fixed",
                "completion": "sync",
                "pathParams": {"id": "agreementId"},
            }
        ],
    )
    result = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-agr-orphan"},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert call("GET", f"{SYSTEMS}/agreement-orphan").status == 404


# -- Scenario: the invoke path-parameter substitution (ADR-0018) ------------


def test_integration_hub__invoke_path_param_substituted__completed_on_registered_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario: A read-by-id operation is invoked with the payload value
    substituted into the path — the hub sends
    ``GET <base>/tmf-api/agreementManagement/v5/agreement/agr-1`` and returns
    the system's response with status ``completed``."""
    _seed_agreement_system()
    fake = _FakePinnedClient()
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _FixedTransport(fake)
    )
    result = _invoke_agreement("agr-1")
    assert result.status == 200, result.body
    assert result.body["status"] == "completed"
    assert result.body["data"] == {"id": "agr-1", "status": "active"}
    assert fake.requests[0]["url"] == (
        "https://agreement-sim.test/tmf-api/agreementManagement/v5/agreement/agr-1"
    )
    assert fake.requests[0]["method"] == "GET"


def test_integration_hub__invoke_path_param_url_encoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario: A substituted value is URL-encoded — ``agr 1`` reaches the
    target as the encoded segment ``agr%201``."""
    _seed_agreement_system()
    fake = _FakePinnedClient()
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _FixedTransport(fake)
    )
    result = _invoke_agreement("agr 1")
    assert result.status == 200, result.body
    url = str(fake.requests[0]["url"])
    assert "/agreement/agr%201" in url
    assert " " not in url.split("/agreement/", 1)[1]


def test_integration_hub__invoke_without_path_params__verbatim_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario: Operations without path parameters are unchanged — the
    target URL is the entry's base endpoint followed by the operation path
    verbatim."""
    seed_system(
        dsql(),
        operations=[
            {
                "name": "getStatus",
                "method": "GET",
                "path": "/status",
                "completion": "sync",
            }
        ],
    )
    fake = _FakePinnedClient(body={"state": "active"})
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _FixedTransport(fake)
    )
    result = call(
        "POST",
        "/invoke",
        json_body={
            "systemId": "cosmos",
            "operation": "getStatus",
            "payload": {},
            "idempotencyKey": "seam-verbatim-1",
            "correlationId": "corr-verbatim",
        },
    )
    assert result.status == 200, result.body
    assert result.body["status"] == "completed"
    assert fake.requests[0]["url"] == "https://cosmos-sim.test/status"


@pytest.mark.parametrize("payload", [{}, {"agreementId": ""}, {"agreementId": None}])
def test_integration_hub__invoke_missing_path_param__failed_no_request(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]
) -> None:
    """Scenario: A missing or empty payload value fails the invoke without
    calling the target — ``failed`` with the non-retryable code
    ``missing-path-param`` naming the field; no request is sent."""
    _seed_agreement_system()
    fake = _FakePinnedClient()
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _FixedTransport(fake)
    )
    result = call(
        "POST",
        "/invoke",
        json_body={
            "systemId": "agreement-system",
            "operation": "getAgreement",
            "payload": payload,
            "idempotencyKey": "seam-agr-missing",
            "correlationId": "corr-agr-missing",
        },
    )
    assert result.status == 200, result.body
    assert result.body["status"] == "failed"
    assert result.body["error"]["retryable"] is False
    assert result.body["error"]["code"] == "missing-path-param"
    assert "agreementId" in result.body["error"]["message"]
    assert fake.requests == []


def test_integration_hub__invoke_path_param_host_redirect__stays_on_registered_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario: Substitution cannot redirect the call to another host — a
    ``//evil.example.com/x`` value is substituted as an encoded path segment
    only; the call stays on the registered base endpoint (the SSRF guard
    validates the fully-substituted URL)."""
    _seed_agreement_system()
    fake = _FakePinnedClient()
    monkeypatch.setattr(
        hub_transports, "RestTransport", lambda **kw: _FixedTransport(fake)
    )
    result = _invoke_agreement("//evil.example.com/x")
    assert result.status == 200, result.body
    url = str(fake.requests[0]["url"])
    assert url.startswith("https://agreement-sim.test/")
    assert "%2F%2Fevil.example.com%2Fx" in url
    assert "://evil.example.com" not in url


# ===========================================================================
# Query-parameter declarations (add-installed-base-read-and-adopt, task 8.1 —
# ADR-0025 / SR-TM-2): the save-time validation surface of the hub contract.
# The invoke wire shape (InvokeRequest/InvokeResult) is untouched; the
# substitution itself is pinned by the service's unit suite
# (test_invoke.py::test_filtered_collection_read_appends_every_present_field
# and the falsy-zero/encoding/SSRF pins) and by the inventory-sync contract
# suite's read legs. These pin the save-time 400s and the round-trip.
# ===========================================================================

#: The inventory read operation the registry entry declares (design ›
#: Integration): ``GET /tmf-api/inventoryManagement/v5/serviceInventory`` with
# the ``queryParams`` mapping — the shape
# ``scripts/register-inventory-simulator.py`` seeds.
_LIST_SERVICE_OP: dict[str, object] = {
    "name": "listServiceInventory",
    "method": "GET",
    "path": "/tmf-api/inventoryManagement/v5/serviceInventory",
    "completion": "sync",
    "queryParams": {
        "customerId": "customerId",
        "siteId": "siteId",
        "state": "state",
        "offset": "offset",
        "limit": "limit",
    },
}


def test_integration_hub__query_params_declaration__round_trips() -> None:
    """A valid ``queryParams`` declaration is saved and read back verbatim
    (the contract's ``IntegrationSystemOperation.queryParams``)."""
    body = _system_body(
        "inventory-qp",
        kind="inventory",
        operations=[_LIST_SERVICE_OP],
    )
    result = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-inventory-qp"},
        json_body=body,
    )
    assert result.status == 201, result.body
    operation = result.body["operations"][0]
    assert operation["queryParams"] == {
        "customerId": "customerId",
        "siteId": "siteId",
        "state": "state",
        "offset": "offset",
        "limit": "limit",
    }
    # The entry is readable with the declaration intact.
    read_back = call("GET", f"{SYSTEMS}/inventory-qp")
    assert read_back.status == 200
    assert read_back.body["operations"][0]["queryParams"] == operation["queryParams"]


def test_integration_hub__query_param_empty_value__400_naming_operation() -> None:
    """Scenario "An invalid query-parameter declaration is rejected at save
    time": a ``queryParams`` value that is not a non-empty payload field name
    is a TMF 400 naming the operation; no entry is created or changed."""
    for bad_value in ("", 42, {"nested": True}):
        body = _system_body(
            f"inventory-qp-bad-{bad_value!r}",
            kind="inventory",
            operations=[
                {
                    **_LIST_SERVICE_OP,
                    "queryParams": {"customerId": bad_value},
                }
            ],
        )
        result = call(
            "POST",
            SYSTEMS,
            headers={"Idempotency-Key": f"create-inventory-qp-bad-{bad_value!r}"},
            json_body=body,
        )
        _assert_tmf_error(result, 400)
        assert "listServiceInventory" in str(result.body.get("message", ""))
    assert call("GET", f"{SYSTEMS}/inventory-qp-bad-''").status == 404


def test_integration_hub__query_param_bad_charset_name__400() -> None:
    """SR-TM-2 save-time hardening: a ``queryParams`` **name** outside
    ``^[A-Za-z0-9._-]{1,64}$`` is a TMF 400 (names enter the URL raw); a
    dotted name like ``productSpecification.id`` remains expressible."""
    for bad_name in ("customer id", "cust&x", "a" * 65):
        body = _system_body(
            f"inventory-qp-name-{bad_name!r}",
            kind="inventory",
            operations=[
                {
                    **_LIST_SERVICE_OP,
                    "queryParams": {bad_name: "customerId"},
                }
            ],
        )
        result = call(
            "POST",
            SYSTEMS,
            headers={"Idempotency-Key": f"create-inventory-qp-name-{bad_name!r}"},
            json_body=body,
        )
        _assert_tmf_error(result, 400)
        assert "listServiceInventory" in str(result.body.get("message", ""))
    # A dotted name is expressible (the contract's example).
    body = _system_body(
        "inventory-qp-dotted",
        kind="inventory",
        operations=[
            {
                **_LIST_SERVICE_OP,
                "queryParams": {"productSpecification.id": "specId"},
            }
        ],
    )
    result = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-inventory-qp-dotted"},
        json_body=body,
    )
    assert result.status == 201, result.body


def test_integration_hub__query_params_on_queue_transport__400() -> None:
    """A queue-transport operation may not declare ``queryParams`` (the
    substitution is a REST-transport behavior)."""
    body = _system_body(
        "inventory-qp-queue",
        kind="inventory",
        queue={
            "type": "sqs",
            "destination": "arn:aws:sqs:us-east-2:123456789012:galaxy-inventory-qp",
        },
        operations=[
            {
                "name": "dispatch",
                "transport": "queue",
                "completion": "callback",
                "externalRefPath": "$.messageId",
                "queryParams": {"customerId": "customerId"},
            }
        ],
    )
    result = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-inventory-qp-queue"},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert call("GET", f"{SYSTEMS}/inventory-qp-queue").status == 404


def test_integration_hub__operation_without_query_params__unchanged() -> None:
    """Scenario "Operations without query parameters are unchanged": an
    operation declaring no ``queryParams`` saves and reads back exactly as
    before this capability existed (no ``queryParams`` key forced on it)."""
    body = _system_body(
        "inventory-noqp",
        kind="inventory",
        operations=[
            {
                "name": "getServiceInventory",
                "method": "GET",
                "path": "/tmf-api/inventoryManagement/v5/serviceInventory/{id}",
                "completion": "sync",
                "pathParams": {"id": "id"},
            }
        ],
    )
    result = call(
        "POST",
        SYSTEMS,
        headers={"Idempotency-Key": "create-inventory-noqp"},
        json_body=body,
    )
    assert result.status == 201, result.body
    operation = result.body["operations"][0]
    assert operation.get("queryParams") is None
