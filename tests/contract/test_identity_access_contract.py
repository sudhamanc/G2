"""Contract test: the identity-access API vs contracts/openapi/identity-access.yaml.

Task 7.1 of add-identity-access. Schemathesis drives the real
``identity_access.router.handler`` (via the WSGI adapter in
``identity_wsgi.py``) with generated requests and validates every response
against the OpenAPI contract: status-code conformance, content type, TMF
``Error`` bodies, resource schemas, ``Idempotency-Key`` / paging / ``fields=``
conventions.

The harness runs a **healthy admin** configuration (see ``identity_wsgi.py``):
a verified admin caller is injected in place of JWT verification and the
policy client always returns ``ALLOW``. The paths that are therefore
**unreachable in this harness** — and covered by the unit suites instead —
are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here), but the token's content is not
  verified. ``packages/py-common/tests/test_auth.py``
  (``test_tampered_signature_is_rejected``, ``test_expired_token_is_rejected``,
  ``test_id_token_is_rejected``, ``test_wrong_audience_is_rejected``, …) and
  ``test_handler.py``
  (``test_protected_handler_rejects_missing_token_with_tmf_401``) cover the
  rest;
- **403** (policy deny): ``packages/py-common/tests/test_policy.py``
  (``test_explicit_deny_raises_403_and_writes_denied_audit``) and the handler
  unit tests (``test_create_role_non_admin_403``,
  ``test_pm_unassigned_item_403_with_no_item_data``, …);
- **503** (policy service unavailable, fail closed): ``test_policy.py``
  (``test_vp_error_fails_closed_503_with_failed_audit``,
  ``test_force_fail_toggle_fails_closed_without_calling_vp``).

The 500 path is reachable only through contained unexpected failures; the
handler's error mapping is covered by ``packages/py-common/tests/
test_handler.py`` (``test_unmapped_exception_contained_500``,
``test_500_matches_tmf_error_shape``).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract -q

After the dev deployment (task 9.2) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/identity-access.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-IdentityAccess"]["IdentityAccessApiUrl"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings  # noqa: E402

from identity_wsgi import app, reset_harness  # noqa: E402
from schemathesis.pytest import parametrize  # noqa: E402
from schemathesis.specs.openapi.checks import (  # noqa: E402
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

# test-4 — deterministic case generation. Schemathesis drives hypothesis; with
# a random seed the generated cases (and therefore which checks fire) change on
# every run, which made the suite a flaky gate. derandomize derives the seed
# from the test id, database=None stops replaying stale stored examples, and
# deadline=None keeps slow generated cases from tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests (test-4).

    The idempotency gateway keys its records on the ``Idempotency-Key`` value
    alone. Without this reset a key generated for one operation can replay
    another operation's stored response (e.g. a PATCH surfacing a prior POST's
    201), so one operation's result leaks into another's.
    """
    import os

    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ.get("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract")
    # delete_item requires only the key-schema attributes, not the whole scanned
    # item (passing the full item raises ValidationException: key does not match
    # the schema). Read the key schema once and project each item onto it.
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


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL/Cognito + an empty idempotency table before every test (test-4).

    Each parametrized test is one operation; giving it a clean inventory and an
    empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the health contract test, which has no
#: moto mock and no idempotency table; the flag keeps the hook a no-op there
#: instead of letting boto3 reach real AWS.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case (test-4).

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside that
    one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the stored
    201 for the invalid body, tripping ST201 even though the handler correctly
    rejects it (verified by ``services/identity-access/tests/test_roles.py``).
    Clearing the store per case makes every generated case evaluate
    independently, which is what a conformance suite needs — idempotency replay
    semantics are covered by the unit tests, not here.

    Gated on ``_moto_idempotency_active``: the hook is global, so it also fires
    for the health contract test, which has no moto mock; clearing there would
    make boto3 call real AWS.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> None:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Every command operation carries the contract-required ``Idempotency-Key``
    header, so the idempotency gateway persists its records here (the same
    pattern as ``services/identity-access/tests/conftest.py``'s
    ``moto_table`` fixture).
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


# The harness serves the contract at /openapi.json (see identity_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(identity=schema)
def test_identity_access_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``Role``, ``UserRole``, ``User``, ``CustomerAssignment``, ``AuditEntry``,
    ``DemoCustomer``, ``DemoCustomerRecord``) on success responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/identity-access/tests/test_router.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (the ST202 / ``RejectedPositiveData`` check) is
    excluded for the three create operations whose bodies reference resources that
    must already exist — ``POST /userRole`` (role, user), ``POST
    /customerAssignment`` (user, customer) and ``POST /programAssignment``
    (program manager, project manager). Its premise — every schema-valid
    request is accepted — does not hold there: Schemathesis generates references
    that are schema-valid but absent from the seeded inventory, and the handlers
    correctly reject them (a TMF 400 for an unknown customer/role;
    ``assignments.py``: "unknown -> 400, no assignment created"). The
    referential-integrity validation is covered by unit tests
    (``services/identity-access/tests/test_user_roles.py`` and
    ``test_assignments.py``); the contract test cannot generate references that
    resolve, so this check is not applicable to those operations. ``createRole``
    carries no references and is not excluded.
    """
    excluded_checks = [unsupported_method, ignored_auth]
    if case.method == "POST" and case.operation.path in {
        "/userRole",
        "/customerAssignment",
        "/programAssignment",
    }:
        excluded_checks.append(positive_data_acceptance)
    case.call_and_validate(excluded_checks=excluded_checks)