"""Contract test: GET /health vs contracts/openapi/health.yaml (200 path).

Task 5.2 of add-platform-baseline. Schemathesis drives the real Lambda
handler (via the WSGI adapter in ``health_wsgi.py``) with generated requests
and validates every response against the OpenAPI contract: status-code
conformance, content type, and response schema (``HealthStatus``:
``status`` const ``"ok"``, non-empty ``version``, no extra properties).

The 500 path is **not** exercised here: it is reachable only through the
test-only ``HEALTH_FORCE_FAIL`` toggle or a missing ``BUILD_VERSION``
environment variable, neither of which exists in a healthy deployment (the
stack never sets the toggle — threat model TM-02, asserted in
``infra/test/baseline-stack.test.ts``). The 500 path is covered by the
handler's unit tests instead:
``services/health/tests/test_handler.py``
(``test_forced_failure_returns_500_tmf_error``,
``test_missing_build_version_returns_500``,
``test_empty_build_version_returns_500``).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract -q

After the dev deployment (task 7.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/health.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-Baseline"]["HealthEndpointUrl"])')" \
        --checks all
"""

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from health_wsgi import app
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import unsupported_method

# The harness serves the contract at /openapi.json (see health_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(health=schema)
def test_health_endpoint_conforms_to_contract(case) -> None:
    """Every generated GET /health request must answer per the contract.

    The healthy harness answers 200 with ``{"status": "ok", "version": ...}``;
    schemathesis validates status-code conformance, content type and the
    ``HealthStatus`` response schema on every call.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the API Gateway edge, which answers 404 for
    unrouted methods. The GET-only routing is asserted in
    ``infra/test/baseline-stack.test.ts`` (``RouteKey: 'GET /health'``), and
    the harness mirrors the edge (404 for non-GET).
    """
    case.call_and_validate(excluded_checks=[unsupported_method])
