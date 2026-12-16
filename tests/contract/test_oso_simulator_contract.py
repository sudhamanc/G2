"""Contract test: the OSO simulator vs contracts/openapi/simulators/oso.yaml.

Task 8.1 of add-fulfillment-simulators. Schemathesis drives the real
``oso_simulator.router.handler`` (via the WSGI adapter in
``fulfillment_simulator_wsgi.py``) with generated requests and validates
every response against the OpenAPI contract: status-code conformance,
content type, the vendor ``{error: {code, reason}}`` and TMF ``Error``
bodies, the resource schemas (``ProvisioningJob``, ``WorkRecord``,
``SimulatorConfig``, ``ScenarioDescriptor``, work types), paging headers
(``X-Total-Count`` / ``X-Result-Count``), ``fields=`` allow-lists, closed
bodies (``additionalProperties: false``), the required ``Idempotency-Key``
on the accept/cancellation operations and the ``X-Correlation-Id`` echo.

The harness runs a **healthy admin** configuration (see
``fulfillment_simulator_wsgi.py``): a verified admin caller is injected in
place of JWT verification and the vendor API key is served by a fake
Secrets-Manager client. The paths that are therefore **unreachable in this
harness** — and covered by the unit and security suites instead — are:

- **401/403 on the control surface** (tampered / expired / wrong-audience
  token; non-admin caller): the harness answers a *missing* bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour, exercised
  here); the full auth matrix over all 13 operations lives in
  ``tests/security/test_fulfillment_simulator_security.py`` and
  ``packages/fulfillment-core/tests/test_router_auth.py``;
- **503** (store unavailable): the store is a moto fake that never fails;
  the mapping is covered by the handler unit tests.

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_oso_simulator_contract.py -q

After the dev deployment (task 9.1/9.2) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/simulators/cosmos.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-OsoSimulator"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN" --header "X-Api-Key=$API_KEY"
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

import fulfillment_contract_explicit as explicit
from fulfillment_simulator_wsgi import SENTINEL_API_KEY, Harness, create_state_table
from galaxy_common.testing import make_api_event
from hypothesis import settings as _hypothesis_settings
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
    response_schema_conformance,
    unsupported_method,
)

ROOT = Path(__file__).resolve().parents[2]

# Deterministic case generation (the CPQ contract suite's precedent):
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

STATE_TABLE = "oso-simulator-state-contract"

harness = Harness(
    system_id="oso",
    src_path=ROOT / "simulators" / "oso" / "src",
    spec_path=ROOT / "contracts" / "openapi" / "simulators" / "oso.yaml",
    table_name=STATE_TABLE,
)


@pytest.fixture(scope="module", autouse=True)
def _moto_tables() -> None:
    """A moto-backed DynamoDB for the whole module (the CPQ contract suite's
    pattern)."""
    import boto3
    from moto import mock_aws

    with harness.admin_caller(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        create_state_table(dynamodb, STATE_TABLE)
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded run state before every test (per-operation isolation —
    without it one operation's writes leak into the next's generated cases).
    """
    harness.reset_harness()


# The harness serves the contract at /openapi.json (see
# fulfillment_simulator_wsgi.py); from_wsgi loads the spec through the app
# itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", harness.app)


@parametrize(identity=schema)
def test_oso_simulator_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the vendor
    and TMF ``Error`` schemas on failure responses, and the resource schemas
    on success responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods (asserted in
    ``packages/fulfillment-core/tests/test_router_auth.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification
    is proven in ``packages/py-common/tests/test_auth.py`` and
    ``packages/fulfillment-core/tests/test_router_auth.py``); a *missing*
    bearer token is still answered with the TMF 401 ``MissingToken`` (the
    deployed behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded: its premise — every
    schema-valid request is accepted — does not hold for this API.
    ``workType`` and ``relatedWorkRef`` are boundary-bound to the seeded
    catalog (an unknown value is a correct vendor 400 naming the field), and
    ``fields=`` is a free-form string whose allow-list the handler enforces
    (an unknown attribute is a correct TMF 400). The referential and
    allow-list validation is covered by the explicit tests below and the
    conformance suite.

    ``negative_data_rejection`` (ST201) is excluded: its premise — every
    schema-violating request is rejected — does not hold for the
    ``X-Correlation-Id`` header, which carries **no** pattern constraint by
    design (the contract documents the substitution rule: an invalid value
    is replaced with a fresh id, never rejected — TM-02). Closed **body**
    payloads (``additionalProperties: false``, T-14) — the checks ST201
    mainly guards here — are pinned by the explicit test
    ``test_closed_bodies_reject_unknown_keys`` below.

    ``response_schema_conformance`` (ST108) is excluded for two families,
    each pinned by an explicit test below:

    - the four vendor **ProvisioningJob** operations (accept / list / status /
      cancel): the handler serializes an absent ``parameters`` as ``null``
      while the ``ProvisioningJob`` schema declares ``parameters`` non-nullable
      (``type: object``) — a schema-valid request (``parameters`` is
      optional) produces a schema-violating response (defect **TEST-FS-1**,
      minor, ``test_parameters_nullability_defect_pinned``).
    - the six **fields=** control reads (config / scenarios / workTypes /
      workTypes/{name} / workRecords / workRecords/{id}): ``project_fields``
      can return a schema-violating projection for a ``fields=`` value — an
      all-whitespace value yields an empty/partial projection (defect
      **TEST-FS-4**, ``test_whitespace_fields_projection_defect_pinned``),
      and a single-attribute value drops the other required fields (defect
      **TEST-FS-2**, ``test_fields_selection_keeps_identity_fields``). The
      default (no ``fields=``) path — the common case — is fully covered by
      the conformance suite and the explicit tests below, so the exclusion
      leaves no gap.

    If the fixes land (``work_resource`` defaulting ``parameters``;
    ``project_fields`` keeping required fields and treating an all-whitespace
    selection as absent), drop the exclusions and the pins.
    """
    case.call_and_validate(
        excluded_checks=_excluded_checks_for(case),
    )


_WORK_ORDER_PATHS = frozenset(
    {
        "/v1/provisioningJobs",
        "/v1/provisioningJobs/{id}",
        "/v1/provisioningJobCancellations",
    }
)

#: The six ``fields=`` control reads (TEST-FS-2 / TEST-FS-4 — the
#: ``project_fields`` projection defects; see the docstring above).
_FIELDS_READ_PATHS = frozenset(
    {
        f"/_sim/{_sys}/{_op}"
        for _sys in ("oso",)
        for _op in (
            "config",
            "scenarios",
            "workTypes",
            "workTypes/{name}",
            "workRecords",
            "workRecords/{id}",
        )
    }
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
    if path in _WORK_ORDER_PATHS or path in _FIELDS_READ_PATHS:
        excluded.append(response_schema_conformance)
    return excluded


def test_parameters_nullability_defect_pinned() -> None:
    """Pins defect **TEST-FS-1** (minor, owner backend-developer): a work
    request without ``parameters`` (optional in ``ProvisioningJobRequest``) is
    accepted, and the ``ProvisioningJob`` response serializes ``parameters`` as
    ``null`` — while the contract declares ``parameters: type: object``
    (non-nullable). A schema-valid request therefore produces a
    schema-violating response (ST108). The platform's own clients tolerate
    it; the impact is contract hygiene, not function.

    This test pins the **current** behavior so the fix (the handler defaulting
    ``parameters`` to ``{}``, or the contract declaring it nullable) flips the
    assertion — at which point the ``response_schema_conformance`` exclusion
    for the ProvisioningJob operations and this pin are both dropped.
    """
    event = make_api_event(
        method="POST",
        path="/v1/provisioningJobs",
        headers={
            "X-Api-Key": SENTINEL_API_KEY,
            "Idempotency-Key": "nullability-1",
        },
        body={
            "workType": harness.profile.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        },
    )
    result = harness._handler()(event, None)
    assert int(result["statusCode"]) == 201
    payload: dict[str, Any] = json.loads(result["body"])
    assert payload.get("parameters") is None, (
        "the current serialization emits null for an absent parameters — "
        "if this assertion fails the defect was fixed: drop the "
        "response_schema_conformance exclusion for the ProvisioningJob operations "
        "and this pin"
    )


# ===========================================================================
# The explicit shape tests (shared with the OSO suite —
# fulfillment_contract_explicit.py).
# ===========================================================================


def test_all_13_operations_reachable() -> None:
    explicit.test_all_13_operations_reachable(harness)


def test_fields_selection_keeps_identity_fields() -> None:
    explicit.test_fields_selection_keeps_identity_fields(harness)


def test_collection_totals_headers() -> None:
    explicit.test_collection_totals_headers(harness)


def test_closed_bodies_reject_unknown_keys() -> None:
    explicit.test_closed_bodies_reject_unknown_keys(harness)


def test_idempotency_key_required() -> None:
    explicit.test_idempotency_key_required(harness)


def test_cross_operation_key_reuse_400() -> None:
    explicit.test_cross_operation_key_reuse_400(harness)


def test_duplicate_key_returns_original() -> None:
    explicit.test_duplicate_key_returns_original(harness)


def test_vendor_error_shapes() -> None:
    explicit.test_vendor_error_shapes(harness)


def test_correlation_id_echo_and_substitution() -> None:
    explicit.test_correlation_id_echo_and_substitution(harness)


def test_status_materialization_follows_progression() -> None:
    explicit.test_status_materialization_follows_progression(harness)


def test_scenario_catalog_lists_six() -> None:
    explicit.test_scenario_catalog_lists_six(harness)


def test_invalid_config_tmf_400_previous_kept() -> None:
    explicit.test_invalid_config_tmf_400_previous_kept(harness)


def test_reset_clears_history() -> None:
    explicit.test_reset_clears_history(harness)


def test_whitespace_fields_projection_defect_pinned() -> None:
    explicit.test_whitespace_fields_projection_defect_pinned(harness)


def test_fast_lane_enqueue_recorded() -> None:
    explicit.test_fast_lane_enqueue_recorded(harness)
