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
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-Identity"]["IdentityApiUrl"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from identity_wsgi import app  # noqa: E402
from schemathesis.pytest import parametrize  # noqa: E402
from schemathesis.specs.openapi.checks import (  # noqa: E402
    ignored_auth,
    unsupported_method,
)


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

    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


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
    """
    case.call_and_validate(excluded_checks=[unsupported_method, ignored_auth])