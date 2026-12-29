"""Contract test: the service-catalog API vs contracts/openapi/service-catalog.yaml.

Task 7.1 of add-service-catalog. Schemathesis drives the real
``service_catalog.router.handler`` (via the WSGI adapter in
``service_catalog_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the resource schemas (``ServiceSpecification``,
``DecompositionRule``, ``FulfillmentPattern``, ``PlanPreview``), the TMF630
conventions (``offset``/``limit`` paging with ``X-Total-Count`` /
``X-Result-Count``, top-level-only ``fields=``, ``application/merge-patch+json``,
``Idempotency-Key`` on the creation commands) and the closed create/update
payloads (``additionalProperties: false`` — threat T1).

The harness runs a **healthy service-designer** configuration (see
``service_catalog_wsgi.py``): a verified serviceDesigner caller is injected in
place of JWT verification and the policy client returns ``ALLOW`` by default.
The paths that are therefore **unreachable in this harness** — and covered by
the unit suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/service-catalog/tests/test_api_router.py``
  (``test_unauthenticated_callers_get_a_tmf_401``) covers the router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the audit behaviour is covered by
  ``packages/py-common/tests/test_policy.py`` and the service's
  ``test_api_router.py``.

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/
503), the lifecycle and publication gates, the idempotency behaviour on the
creation commands, the paging headers, ``fields=``, the delete/retire guards
and the event envelope invariants (one envelope per transition, subject =
version id, ``correlationid``, no ``orderid``, ``data.eventId`` == ``id``).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_service_catalog_contract.py -q

After the dev deployment (task 9.1/9.2) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/service-catalog.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-ServiceCatalog"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from galaxy_common.tmf import TmfApiError, TmfErrorKind
from hypothesis import settings as _hypothesis_settings
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
    unsupported_method,
)
from service_catalog.product_catalog_client import (
    ModifierDeclarationView,
    ProductSpecView,
)
from service_catalog_wsgi import (
    ACT1_SHA256,
    PATTERN_BUILD_APPROVED_ID,
    PATTERN_CONSTRUCTION_ID,
    PATTERN_DELIVERY_ID,
    PATTERN_DRAFT_ID,
    PATTERN_NO_PONR_ID,
    PATTERN_PUBLISHED_ID,
    PATTERN_RETIRED_ID,
    PATTERN_TWO_PONR_ID,
    PATTERN_UNNAMED_PONR_ID,
    PM_CALLER,
    PSV_ID,
    RULE_ACTIVE_ID,
    SPEC_CFS_ACTIVE_ID,
    SPEC_DRAFT_ID,
    SPEC_RFS_ACTIVE_ID,
    SPEC_TEST_ID,
    app,
    audit_rows,
    call,
    catalog_calls,
    catalog_list_calls,
    published_envelopes,
    reference_dsql,
    registry_ids,
    reset_harness,
    set_caller,
    set_catalog_list_error,
    set_policy,
    set_product,
    set_product_error,
)

# Deterministic case generation (the identity/product-catalog precedent):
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

BASE = "/tmf-api/serviceCatalogManagement/v5"
SPECS = f"{BASE}/serviceSpecification"
PATTERNS = f"{BASE}/fulfillmentPattern"
RULES = f"{BASE}/decompositionRule"
EVALUATE = f"{BASE}/decompositionEvaluation"


def _spec(id_: str) -> str:
    return f"{SPECS}/{id_}"


def _pattern(id_: str) -> str:
    return f"{PATTERNS}/{id_}"


def _rule(id_: str) -> str:
    return f"{RULES}/{id_}"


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

    Every creation command carries the contract-required ``Idempotency-Key``
    header, so the idempotency gateway persists its records here. The table
    name is module-private (``galaxy-idempotency-sc-contract``) and isolated
    from the other harnesses'; the env var is restored on teardown.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    table = "galaxy-idempotency-sc-contract"
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = table
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False
    if previous is None:
        os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
    else:
        os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded inventory + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the other contract test modules; the
#: flag keeps the hook a no-op there.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    Schemathesis drives Hypothesis, which runs many generated cases inside one
    operation test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored 201 for the invalid body, tripping ST201 even though the handler
    correctly rejects it. Clearing the store per case makes every generated
    case evaluate independently — idempotency replay semantics are covered by
    the explicit tests below and the unit tests, not here.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


# The harness serves the contract at /openapi.json (see service_catalog_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(service_catalog=schema)
def test_service_catalog_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``ServiceSpecification``, ``DecompositionRule``, ``FulfillmentPattern``,
    ``PlanPreview``) on success responses — including the paging headers
    (``X-Total-Count`` / ``X-Result-Count``), the ``Location`` header on
    create, and the closed create/update payloads
    (``additionalProperties: false`` — T1: a generated unknown key must be
    answered with a declared status, never silently applied).

    ``unsupported_method`` is excluded: the platform's method gating lives at
    the router, which answers a TMF-shaped 404 for undeclared methods on a
    known route family (asserted in
    ``services/service-catalog/tests/test_api_router.py``).

    ``ignored_auth`` is excluded: the harness injects a verified caller and
    deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour, asserted explicitly below).

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation:
    its premise — every schema-valid request is accepted — does not hold for
    this API. (1) The item operations take a generated ``{id}`` that references
    no seeded resource, and the handler correctly answers a TMF 404; (2)
    ``fields=`` is a free-form string whose allow-list the handler enforces
    (an unknown attribute is a correct 400); (3) the creation payloads are
    closed and domain-validated — a schema-valid body can still reference an
    unknown product specification version or a non-active service
    specification, which the handler correctly rejects. The referential and
    domain validation is covered by the explicit tests below and
    ``services/service-catalog/tests/``.

    ``negative_data_rejection`` (ST201) is excluded: its premise — every
    schema-violating request is rejected — does not hold for the two header
    parameters that carry a ``maxLength`` the handler deliberately does not
    enforce. ``X-Correlation-Id`` (``maxLength: 64``): design rc-3 states the
    delivered platform rule — a value not matching ``^[A-Za-z0-9._-]{1,64}$``
    is **substituted** with a generated id and echoed, never rejected (the
    explicit test ``test_service_catalog__correlation_id__invalid_replaced_not_echoed``
    pins this). ``Idempotency-Key`` (``maxLength: 256``): the gateway hashes
    the key and never bounds its length. Both are contract-hygiene findings
    (board red-flag m-0139 / defect TEST-SC-1, owner technical-designer): the
    ``maxLength`` constraints promise an enforcement the delivered behaviour
    does not perform. Closed **body** payloads (``additionalProperties: false``,
    T1) — the checks ST201 mainly guards here — are pinned by the explicit
    ``test_service_catalog__merge_patch_allowlist__unknown_key_400`` and the
    service's unit suites.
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
# guarantee (every error status, idempotency, paging, fields=, guards, event
# envelopes). Each maps to a spec-delta scenario or a threat-model mitigation
# (see factory/test-report.md).
# ===========================================================================


def _assert_tmf_error(result, status: int) -> None:
    """The TMF ``Error`` shape: declared status, non-empty ``code``/``reason``."""
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _collection_count(path: str) -> int:
    result = call("GET", path)
    assert result.status == 200
    return int(result.headers["x-total-count"])


# ---------------------------------------------------------------------------
# Requirement: Service specification management follows TMF633/TMF630
# ---------------------------------------------------------------------------


def test_service_catalog__create_cfs__returns_201_location_and_reads_back() -> None:
    """Scenario: Create a customer-facing service specification."""
    created = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-create-cfs"},
        json_body={
            "name": "Managed SD-WAN Site",
            "description": "Customer-facing managed SD-WAN service per site.",
            "serviceRole": "CFS",
            "familyName": "Enterprise SD-WAN Access",
        },
    )
    assert created.status == 201
    assert created.headers.get("location"), "201 must carry a Location header"
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "ServiceSpecification"
    assert body["serviceRole"] == "CFS"
    assert body["version"] == 1
    assert body["lifecycleStatus"] == "draft"
    assert body["fulfillable"] is False
    read = call("GET", _spec(body["id"]))
    assert read.status == 200
    assert read.body["id"] == body["id"]
    assert read.body["name"] == "Managed SD-WAN Site"


def test_service_catalog__collection_retrieval__reports_totals() -> None:
    """Scenario: Collection retrieval reports totals."""
    page = call("GET", f"{SPECS}?offset=0&limit=2")
    assert page.status == 200
    assert len(page.body) == 2
    assert page.headers["x-total-count"] == "4"  # the seeded inventory
    assert page.headers["x-result-count"] == "2"
    second = call("GET", f"{SPECS}?offset=2&limit=10")
    assert len(second.body) == 2
    assert second.headers["x-total-count"] == "4"
    assert second.headers["x-result-count"] == "2"
    first_ids = {item["id"] for item in page.body}
    second_ids = {item["id"] for item in second.body}
    assert not first_ids & second_ids
    assert len(first_ids | second_ids) == 4


def test_service_catalog__collection_filterable__role_and_state() -> None:
    """Scenario: Collection is filterable by role and state."""
    result = call("GET", f"{SPECS}?lifecycleStatus=active&serviceRole=RFS")
    assert result.status == 200
    assert len(result.body) == 1
    assert result.body[0]["id"] == str(SPEC_RFS_ACTIVE_ID)
    assert result.body[0]["serviceRole"] == "RFS"
    assert result.body[0]["lifecycleStatus"] == "active"


def test_service_catalog__fields_selection__identity_and_selection() -> None:
    """Scenario: Fields selection."""
    one = call("GET", f"{_spec(str(SPEC_CFS_ACTIVE_ID))}?fields=name,lifecycleStatus")
    assert one.status == 200
    assert {
        "id",
        "href",
        "@type",
        "name",
        "lifecycleStatus",
    } <= set(one.body)
    assert "description" not in one.body
    assert "characteristics" not in one.body
    refused = call("GET", f"{SPECS}?fields=characteristics.name")
    _assert_tmf_error(refused, 400)
    assert "characteristics.name" in refused.body["message"]


def test_service_catalog__partial_update__merge_patch_changes_only_description() -> (
    None
):
    """Scenario: Partial update via merge-patch."""
    before = call("GET", _spec(str(SPEC_DRAFT_ID))).body
    patched = call(
        "PATCH",
        _spec(str(SPEC_DRAFT_ID)),
        json_body={"description": "Revised description for the draft version."},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200
    assert patched.body["description"] == "Revised description for the draft version."
    for key in ("id", "name", "lifecycleStatus", "version", "familyName", "href"):
        assert patched.body[key] == before[key], f"{key} must be unchanged"


def test_service_catalog__unknown_specification__tmf_404() -> None:
    """Scenario: Unknown specification and invalid payload (read leg)."""
    _assert_tmf_error(call("GET", _spec("ss-does-not-exist")), 404)
    _assert_tmf_error(call("GET", _spec(str(uuid.uuid4()))), 404)


def test_service_catalog__invalid_creation_payload__rejected_400_nothing_created() -> (
    None
):
    """Scenario: Unknown specification and invalid payload (create leg)."""
    before = _collection_count(SPECS)
    _assert_tmf_error(
        call(
            "POST",
            SPECS,
            headers={"Idempotency-Key": "key-no-name"},
            json_body={"description": "no name here"},
        ),
        400,
    )
    _assert_tmf_error(
        call(
            "POST",
            SPECS,
            headers={"Idempotency-Key": "key-xfs"},
            json_body={"name": "Bad Role Spec", "serviceRole": "XFS"},
        ),
        400,
    )
    assert _collection_count(SPECS) == before, "nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Service specification lifecycle with enforced transitions
# ---------------------------------------------------------------------------


def test_service_catalog__lifecycle_progression__valid_transitions_succeed() -> None:
    """Scenario: Valid lifecycle progression (draft → test → active)."""
    created = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-progression"},
        json_body={"name": "Progression Spec", "serviceRole": "CFS"},
    )
    assert created.status == 201
    spec_id = created.body["id"]
    for target in ("test", "active"):
        step = call(
            "PATCH",
            _spec(spec_id),
            json_body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        assert step.status == 200
        assert step.body["lifecycleStatus"] == target
    read = call("GET", _spec(spec_id)).body
    assert read["lifecycleStatus"] == "active"


def test_service_catalog__invalid_transition__rejected_409_state_unchanged() -> None:
    """Scenario: Invalid transition is rejected (draft → active)."""
    refused = call(
        "PATCH",
        _spec(str(SPEC_DRAFT_ID)),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    state = call("GET", _spec(str(SPEC_DRAFT_ID))).body
    assert state["lifecycleStatus"] == "draft"


def test_service_catalog__retired_terminal__cannot_reactivate() -> None:
    """Scenario: Retired specification cannot be reactivated."""
    retired = call(
        "PATCH",
        _spec(str(SPEC_RFS_ACTIVE_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    # The seeded active rule targets this spec → the retire is refused (409).
    _assert_tmf_error(retired, 409)
    # Detach the rule reference first: retire a spec no rule targets.
    draft = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-retire-flow"},
        json_body={"name": "Retire Flow", "serviceRole": "CFS"},
    )
    assert draft.status == 201
    rid = draft.body["id"]
    for target in ("test", "active", "retired"):
        step = call(
            "PATCH",
            _spec(rid),
            json_body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        assert step.status == 200
    refused = call(
        "PATCH",
        _spec(rid),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    state = call("GET", _spec(rid)).body
    assert state["lifecycleStatus"] == "retired"


# ---------------------------------------------------------------------------
# Requirement: Decomposition rules map product specifications to service
# specifications
# ---------------------------------------------------------------------------


def test_service_catalog__save_valid_rule__stored_draft_v1_retrievable() -> None:
    """Scenario: Save a valid decomposition rule."""
    created = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-rule-1"},
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "condition": [
                {
                    "characteristic": "bandwidthMbps",
                    "op": "between",
                    "value": {"min": 100, "max": 1000},
                }
            ],
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                    "characteristicMappings": [
                        {"from": "bandwidthMbps", "to": "bandwidthMbps"}
                    ],
                },
                {
                    "serviceSpecificationId": str(SPEC_RFS_ACTIVE_ID),
                    "serviceRole": "RFS",
                    "multiplicity": "perItem",
                },
            ],
        },
    )
    assert created.status == 201
    assert created.headers.get("location")
    assert created.body["versionNumber"] == 2  # the seeded rule is v1
    assert created.body["lifecycleStatus"] == "draft"
    listed = call("GET", f"{RULES}?productSpecificationVersionId={PSV_ID}")
    assert listed.status == 200
    assert any(item["id"] == created.body["id"] for item in listed.body)


def test_service_catalog__rule_referencing_retired_spec__rejected_400() -> None:
    """Scenario: Rule referencing a retired specification is rejected."""
    # Retire the RFS after removing the rule that targets it.
    retired_rule = call(
        "PATCH",
        _rule(str(RULE_ACTIVE_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    assert retired_rule.status == 200
    retired_spec = call(
        "PATCH",
        _spec(str(SPEC_RFS_ACTIVE_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    assert retired_spec.status == 200
    before = _collection_count(RULES)
    refused = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-rule-retired"},
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_RFS_ACTIVE_ID),
                    "serviceRole": "RFS",
                    "multiplicity": "perItem",
                }
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert str(SPEC_RFS_ACTIVE_ID) in refused.body["message"]
    assert "retired" in refused.body["message"]
    assert _collection_count(RULES) == before, "no rule is stored"


def test_service_catalog__rule_unknown_product_spec__rejected_400() -> None:
    """Scenario: Rule referencing an unknown product specification version."""
    before = _collection_count(RULES)
    refused = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-rule-unknown-ps"},
        json_body={
            "productSpecificationVersionId": str(uuid.uuid4()),
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                }
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "UnknownReference"
    assert _collection_count(RULES) == before, "no rule is stored"


def test_service_catalog__rule_undeclared_characteristic__rejected_400() -> None:
    """Scenario: Rule condition referencing an undeclared characteristic."""
    before = _collection_count(RULES)
    refused = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-rule-colour"},
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "condition": [{"characteristic": "colour", "op": "eq", "value": "red"}],
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                }
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidCondition"
    assert "colour" in refused.body["message"]
    assert _collection_count(RULES) == before, "no rule is stored"


# ---------------------------------------------------------------------------
# Requirement: Decomposition rules are versioned and deterministically selected
# ---------------------------------------------------------------------------


def test_service_catalog__same_input__decomposes_identically() -> None:
    """Scenario: Same input decomposes identically."""
    body = {
        "productSpecificationVersionId": str(PSV_ID),
        "characteristics": {"bandwidthMbps": 500},
        "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
    }
    first = call("POST", EVALUATE, json_body=body)
    second = call("POST", EVALUATE, json_body=body)
    assert first.status == 200
    assert second.status == 200
    assert first.body == second.body
    assert first.body["outcome"] == "MATCHED"
    assert first.body["ruleVersionId"] == str(RULE_ACTIVE_ID)
    assert first.body["ruleVersionNumber"] == 1


def test_service_catalog__activation_retires_predecessor__exactly_one_active() -> None:
    """Scenario: Activating a new version retires the previous one."""
    created = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-rule-v2"},
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "condition": [
                {
                    "characteristic": "bandwidthMbps",
                    "op": "between",
                    "value": {"min": 100, "max": 1000},
                }
            ],
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                    "characteristicMappings": [
                        {"from": "bandwidthMbps", "to": "bandwidthMbps"}
                    ],
                }
            ],
        },
    )
    assert created.status == 201
    v2 = created.body["id"]
    activated = call(
        "PATCH",
        _rule(v2),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    assert activated.status == 200
    assert activated.body["lifecycleStatus"] == "active"
    old = call("GET", _rule(str(RULE_ACTIVE_ID))).body
    assert old["lifecycleStatus"] == "retired"
    actives = call(
        "GET", f"{RULES}?productSpecificationVersionId={PSV_ID}&lifecycleStatus=active"
    )
    assert len(actives.body) == 1
    assert actives.body[0]["id"] == v2


def test_service_catalog__editing_active_rule__refused_409() -> None:
    """Scenario: Editing an active rule version is refused."""
    before = call("GET", _rule(str(RULE_ACTIVE_ID))).body
    refused = call(
        "PATCH",
        _rule(str(RULE_ACTIVE_ID)),
        json_body={
            "condition": [{"characteristic": "bandwidthMbps", "op": "eq", "value": 500}]
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    after = call("GET", _rule(str(RULE_ACTIVE_ID))).body
    assert after["condition"] == before["condition"]


def test_service_catalog__evaluation_selects_matching_condition() -> None:
    """Scenario: Evaluation selects the matching condition."""
    matched = call(
        "POST",
        EVALUATE,
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "characteristics": {"bandwidthMbps": 500},
        },
    )
    assert matched.status == 200
    assert matched.body["outcome"] == "MATCHED"
    assert matched.body["results"]
    no_match = call(
        "POST",
        EVALUATE,
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "characteristics": {"bandwidthMbps": 2000},
        },
    )
    assert no_match.status == 200
    assert no_match.body["outcome"] == "NO_APPLICABLE_RULE"
    assert no_match.body["results"] == []


# ---------------------------------------------------------------------------
# Requirement: Service specifications reference fulfillment patterns
# ---------------------------------------------------------------------------


def test_service_catalog__attach_unpublished_pattern__rejected_400() -> None:
    """Scenario: Referencing an unpublished pattern is rejected."""
    refused = call(
        "PUT",
        f"{_spec(str(SPEC_CFS_ACTIVE_ID))}/fulfillmentPatternRef",
        json_body={"id": str(PATTERN_DRAFT_ID)},
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidPatternReference"
    read = call("GET", _spec(str(SPEC_CFS_ACTIVE_ID))).body
    assert read["fulfillmentPatternRef"]["id"] == str(PATTERN_PUBLISHED_ID)


def test_service_catalog__attach_published_pattern__fulfillable_true() -> None:
    """Scenario: Attaching a published pattern makes the specification fulfillable."""
    # Detach the seeded reference, then re-attach the published pattern.
    detached = call("DELETE", f"{_spec(str(SPEC_CFS_ACTIVE_ID))}/fulfillmentPatternRef")
    assert detached.status == 200
    assert detached.body["fulfillable"] is False
    attached = call(
        "PUT",
        f"{_spec(str(SPEC_CFS_ACTIVE_ID))}/fulfillmentPatternRef",
        json_body={"id": str(PATTERN_PUBLISHED_ID)},
    )
    assert attached.status == 200
    assert attached.body["fulfillable"] is True
    assert attached.body["fulfillmentPatternRef"]["id"] == str(PATTERN_PUBLISHED_ID)
    read = call("GET", _spec(str(SPEC_CFS_ACTIVE_ID))).body
    assert read["fulfillable"] is True


def test_service_catalog__spec_without_pattern__not_fulfillable() -> None:
    """Scenario: Specification without a pattern is not fulfillable."""
    read = call("GET", _spec(str(SPEC_RFS_ACTIVE_ID))).body
    assert read["fulfillable"] is False
    assert "fulfillmentPatternRef" not in read


def test_service_catalog__attach_other_specs_pattern__rejected_400() -> None:
    """Scenario: Pattern of another service specification is rejected."""
    # Create a pattern for the draft spec, publish-path aside: attach validates
    # the owning spec first, so a draft-spec pattern attached to the active CFS
    # is rejected as belonging to another specification.
    created = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-pattern-draft-spec"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_DRAFT_ID)},
            "dslVersion": "1.0",
            "steps": _act1_steps(),
        },
    )
    assert created.status == 201
    refused = call(
        "PUT",
        f"{_spec(str(SPEC_CFS_ACTIVE_ID))}/fulfillmentPatternRef",
        json_body={"id": created.body["id"]},
    )
    _assert_tmf_error(refused, 400)
    assert str(SPEC_DRAFT_ID) in refused.body["message"]


def _act1_steps() -> list[dict]:
    import copy

    from service_catalog_wsgi import ACT1_STEPS

    return copy.deepcopy(ACT1_STEPS)


# ---------------------------------------------------------------------------
# Requirement: Catalog changes are published as events
# ---------------------------------------------------------------------------


def test_service_catalog__spec_activation__publishes_one_envelope() -> None:
    """Scenario: Service specification activation publishes an event."""
    result = call(
        "PATCH",
        _spec(str(SPEC_TEST_ID)),
        headers={"X-Correlation-Id": "corr-1"},
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200
    envelopes = published_envelopes()
    assert len(envelopes) == 1, "exactly one event per successful transition"
    envelope = envelopes[0]
    assert (
        envelope["type"]
        == "galaxy.service-catalog.ServiceSpecificationStateChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:service-catalog"
    assert envelope["subject"] == str(SPEC_TEST_ID), "subject = the version id"
    assert envelope["correlationid"] == "corr-1"
    assert "orderid" not in envelope, "a non-order event carries no orderid"
    assert envelope["data"]["eventId"] == envelope["id"]
    assert (
        envelope["data"]["event"]["serviceSpecification"]["lifecycleStatus"] == "active"
    )


def test_service_catalog__rule_activation__publishes_event() -> None:
    """Scenario: Rule activation publishes an event."""
    created = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-rule-event"},
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                    "characteristicMappings": [
                        {"from": "bandwidthMbps", "to": "bandwidthMbps"}
                    ],
                }
            ],
        },
    )
    assert created.status == 201
    activated = call(
        "PATCH",
        _rule(created.body["id"]),
        headers={"X-Correlation-Id": "corr-rule"},
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    assert activated.status == 200
    envelopes = published_envelopes()
    assert len(envelopes) == 2, "activation + predecessor retirement"
    by_subject = {e["subject"]: e for e in envelopes}
    new_event = by_subject[created.body["id"]]
    assert (
        new_event["type"] == "galaxy.service-catalog.DecompositionRuleStateChangeEvent"
    )
    assert new_event["correlationid"] == "corr-rule"
    assert "orderid" not in new_event
    assert (
        new_event["data"]["event"]["decompositionRule"]["lifecycleStatus"] == "active"
    )
    old_event = by_subject[str(RULE_ACTIVE_ID)]
    assert (
        old_event["data"]["event"]["decompositionRule"]["lifecycleStatus"] == "retired"
    )


def test_service_catalog__rejected_transition__publishes_nothing() -> None:
    """Scenario: Rejected transition publishes nothing."""
    refused = call(
        "PATCH",
        _spec(str(SPEC_DRAFT_ID)),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert published_envelopes() == []


# ---------------------------------------------------------------------------
# Requirement: Service specifications are versioned and immutable once active
# ---------------------------------------------------------------------------


def test_service_catalog__new_version__does_not_mutate_old() -> None:
    """Scenario: New version does not mutate the old one."""
    v1 = call("GET", _spec(str(SPEC_CFS_ACTIVE_ID))).body
    created = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-v2"},
        json_body={
            "name": "Managed SD-WAN Site",
            "familyName": "Managed SD-WAN Site",
            "serviceRole": "CFS",
            "description": "Version 2.",
        },
    )
    assert created.status == 201
    v2 = created.body
    assert v2["id"] != v1["id"]
    assert v2["version"] == 2
    assert v2["lifecycleStatus"] == "draft"
    after = call("GET", _spec(str(SPEC_CFS_ACTIVE_ID))).body
    for key in (
        "id",
        "name",
        "description",
        "lifecycleStatus",
        "version",
        "familyName",
    ):
        assert after[key] == v1[key], f"version 1 must be unchanged ({key})"


def test_service_catalog__editing_active_spec__refused_409() -> None:
    """Scenario: Editing an active version is refused."""
    before = call("GET", _spec(str(SPEC_CFS_ACTIVE_ID))).body
    refused = call(
        "PATCH",
        _spec(str(SPEC_CFS_ACTIVE_ID)),
        json_body={
            "characteristics": [
                {"name": "bandwidthMbps", "valueType": "integer", "required": False}
            ]
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    after = call("GET", _spec(str(SPEC_CFS_ACTIVE_ID))).body
    assert after["characteristics"] == before["characteristics"]


def test_service_catalog__retiring_spec_with_active_rule__refused_409() -> None:
    """Scenario: Retiring a specification used by an active rule is refused."""
    refused = call(
        "PATCH",
        _spec(str(SPEC_RFS_ACTIVE_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert str(RULE_ACTIVE_ID) in refused.body["message"], "the rule is named"
    state = call("GET", _spec(str(SPEC_RFS_ACTIVE_ID))).body
    assert state["lifecycleStatus"] == "active"


def test_service_catalog__deleting_unreferenced_draft__succeeds() -> None:
    """Scenario: Deleting an unreferenced draft succeeds."""
    deleted = call("DELETE", _spec(str(SPEC_DRAFT_ID)))
    assert deleted.status == 204
    _assert_tmf_error(call("GET", _spec(str(SPEC_DRAFT_ID))), 404)


# ---------------------------------------------------------------------------
# Requirement: Service specifications declare typed characteristics
# ---------------------------------------------------------------------------


def test_service_catalog__characteristic_with_constraints__stored_readable() -> None:
    """Scenario: Characteristic with constraints is stored."""
    created = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-bandwidth"},
        json_body={
            "name": "Bandwidth Spec",
            "serviceRole": "CFS",
            "characteristics": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "required": True,
                    "constraints": {"minValue": 10, "maxValue": 1000},
                }
            ],
        },
    )
    assert created.status == 201
    read = call("GET", _spec(created.body["id"])).body
    (characteristic,) = read["characteristics"]
    assert characteristic["name"] == "bandwidthMbps"
    assert characteristic["valueType"] == "integer"
    assert characteristic["required"] is True
    assert characteristic["constraints"]["minValue"] == 10
    assert characteristic["constraints"]["maxValue"] == 1000


def test_service_catalog__contradictory_range__rejected_400_naming() -> None:
    """Scenario: Contradictory range is rejected."""
    before = _collection_count(SPECS)
    refused = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-bad-range"},
        json_body={
            "name": "Bad Range Spec",
            "serviceRole": "CFS",
            "characteristics": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "constraints": {"minValue": 100, "maxValue": 10},
                }
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert "bandwidthMbps" in refused.body["message"]
    assert _collection_count(SPECS) == before, "nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Service catalog resources link to the product catalog
# ---------------------------------------------------------------------------


def test_service_catalog__role_mismatch__rejected_400() -> None:
    """Scenario: Role mismatch is rejected."""
    before = _collection_count(RULES)
    refused = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-role-mismatch"},
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "RFS",  # the spec (and the link) say CFS
                    "multiplicity": "perSite",
                }
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "RoleMismatch"
    assert _collection_count(RULES) == before, "no rule is stored"


# ---------------------------------------------------------------------------
# Requirement: Pattern lifecycle with dry run before publication
# ---------------------------------------------------------------------------


def test_service_catalog__publish_without_dry_run__409_dry_run_required() -> None:
    """Scenario: Publish requires a successful dry run."""
    # Move the draft pattern to test, then try to publish without a dry run.
    moved = call(
        "PATCH",
        _pattern(str(PATTERN_DRAFT_ID)),
        json_body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    assert moved.status == 200
    refused = call(
        "PATCH",
        _pattern(str(PATTERN_DRAFT_ID)),
        json_body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "DryRunRequired"
    state = call("GET", _pattern(str(PATTERN_DRAFT_ID))).body
    assert state["lifecycleStatus"] == "test"


def test_service_catalog__edit_invalidates_dry_run__409() -> None:
    """Scenario: Edit invalidates a prior dry run."""
    # The published pattern has a dry-run record; a test version whose content
    # was edited after its dry run cannot publish.
    created = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-edit-invalidates"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "copyFrom": {"id": str(PATTERN_PUBLISHED_ID)},
        },
    )
    assert created.status == 201
    pid = created.body["id"]
    dry = call(
        "POST",
        f"{_pattern(pid)}/dryRun",
        json_body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(PSV_ID),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}],
            }
        },
    )
    assert dry.status == 200
    moved = call(
        "PATCH",
        _pattern(pid),
        json_body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    assert moved.status == 200
    edited = call(
        "PATCH",
        _pattern(pid),
        json_body={
            "steps": [
                {
                    "id": "notify",
                    "kind": "manualTask",
                    "assigneeRole": "orderOperations",
                    "taskType": "notifyCustomer",
                    "dependsOn": [],
                    "retryPolicy": {
                        "maxAttempts": 1,
                        "initialInterval": "PT1S",
                        "backoffCoefficient": 1,
                        "maxInterval": "PT1S",
                    },
                    "timeout": "P3D",
                    "ponr": False,
                }
            ]
        },
        content_type="application/merge-patch+json",
    )
    assert edited.status == 200
    refused = call(
        "PATCH",
        _pattern(pid),
        json_body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "DryRunRequired"


def test_service_catalog__valid_progression__draft_test_published() -> None:
    """Scenario: Valid progression to published."""
    created = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-progression-pattern"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": _act1_steps(),
        },
    )
    assert created.status == 201
    pid = created.body["id"]
    moved = call(
        "PATCH",
        _pattern(pid),
        json_body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    assert moved.status == 200
    dry = call(
        "POST",
        f"{_pattern(pid)}/dryRun",
        json_body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(PSV_ID),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
            }
        },
    )
    assert dry.status == 200
    assert dry.body["itemCount"] > 0
    published = call(
        "PATCH",
        _pattern(pid),
        json_body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    assert published.status == 200
    assert published.body["lifecycleStatus"] == "published"


def test_service_catalog__pattern_invalid_transition__409() -> None:
    """Scenario: Invalid transition is rejected (draft → published)."""
    refused = call(
        "PATCH",
        _pattern(str(PATTERN_DRAFT_ID)),
        json_body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    state = call("GET", _pattern(str(PATTERN_DRAFT_ID))).body
    assert state["lifecycleStatus"] == "draft"


def test_service_catalog__dry_run__preview_no_side_effects() -> None:
    """Scenario: Dry run returns a plan preview with no side effects."""
    before = call("GET", _pattern(str(PATTERN_DRAFT_ID))).body
    dry = call(
        "POST",
        f"{_pattern(str(PATTERN_DRAFT_ID))}/dryRun",
        json_body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(PSV_ID),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
            }
        },
    )
    assert dry.status == 200
    assert dry.body["patternVersionId"] == str(PATTERN_DRAFT_ID)
    assert dry.body["contentSha256"] == ACT1_SHA256
    assert dry.body["itemCount"] == len(dry.body["items"])
    # No event was published by the dry run.
    assert published_envelopes() == []
    # The pattern content is unchanged.
    after = call("GET", _pattern(str(PATTERN_DRAFT_ID))).body
    assert after["contentSha256"] == before["contentSha256"]
    assert after["steps"] == before["steps"]


def test_service_catalog__dry_run_fan_out__one_item_per_site() -> None:
    """Scenario: Dry run expands fan-out per site."""
    created = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-fanout-pattern"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": [
                {
                    "id": "design",
                    "kind": "callSystem",
                    "system": "oso",
                    "operation": "createDesign",
                    "completionMode": "callback",
                    "dependsOn": [],
                    "retryPolicy": {
                        "maxAttempts": 3,
                        "initialInterval": "PT5S",
                        "backoffCoefficient": 2,
                        "maxInterval": "PT1M",
                    },
                    "timeout": "P2D",
                    "ponr": False,
                },
                {
                    "id": "per_site",
                    "kind": "fanOut",
                    "repeats": ["design"],
                    "dependsOn": [],
                    "retryPolicy": {
                        "maxAttempts": 1,
                        "initialInterval": "PT1S",
                        "backoffCoefficient": 1,
                        "maxInterval": "PT1S",
                    },
                    "timeout": "P1D",
                    "ponr": False,
                },
            ],
        },
    )
    assert created.status == 201
    dry = call(
        "POST",
        f"{_pattern(created.body['id'])}/dryRun",
        json_body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(PSV_ID),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
            }
        },
    )
    assert dry.status == 200
    design_items = [item for item in dry.body["items"] if item["stepId"] == "design"]
    assert len(design_items) == 3, "one design item per site"
    assert {item["siteId"] for item in design_items} == {"site-A", "site-B", "site-C"}


def test_service_catalog__dry_run_invalid_sample__400_nothing_recorded() -> None:
    """Scenario: Invalid sample is rejected (empty sites for a fan-out pattern)."""
    created = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-fanout-invalid-sample"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": [
                {
                    "id": "design",
                    "kind": "callSystem",
                    "system": "oso",
                    "operation": "createDesign",
                    "completionMode": "callback",
                    "dependsOn": [],
                    "retryPolicy": {
                        "maxAttempts": 3,
                        "initialInterval": "PT5S",
                        "backoffCoefficient": 2,
                        "maxInterval": "PT1M",
                    },
                    "timeout": "P2D",
                    "ponr": False,
                },
                {
                    "id": "per_site",
                    "kind": "fanOut",
                    "repeats": ["design"],
                    "dependsOn": [],
                    "retryPolicy": {
                        "maxAttempts": 1,
                        "initialInterval": "PT1S",
                        "backoffCoefficient": 1,
                        "maxInterval": "PT1S",
                    },
                    "timeout": "P1D",
                    "ponr": False,
                },
            ],
        },
    )
    assert created.status == 201
    refused = call(
        "POST",
        f"{_pattern(created.body['id'])}/dryRun",
        json_body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(PSV_ID),
                "sites": [],
            }
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidSample"
    # No success recorded and no event published.
    assert published_envelopes() == []
    read = call("GET", _pattern(created.body["id"])).body
    assert read["dryRunValidated"] is False


# ---------------------------------------------------------------------------
# Requirement: Patterns are versioned and immutable once referenced
# ---------------------------------------------------------------------------


def test_service_catalog__editing_referenced_published__rejected_409() -> None:
    """Scenario: Editing a referenced published version is rejected."""
    before = call("GET", _pattern(str(PATTERN_PUBLISHED_ID))).body
    refused = call(
        "PATCH",
        _pattern(str(PATTERN_PUBLISHED_ID)),
        json_body={"name": "Renamed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    after = call("GET", _pattern(str(PATTERN_PUBLISHED_ID))).body
    assert after["name"] == before["name"]
    assert after["contentSha256"] == before["contentSha256"]


def test_service_catalog__new_pattern_version__old_intact() -> None:
    """Scenario: New version leaves the old one intact."""
    v1 = call("GET", _pattern(str(PATTERN_PUBLISHED_ID))).body
    created = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-pattern-v2"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_CFS_ACTIVE_ID)},
            "copyFrom": {"id": str(PATTERN_PUBLISHED_ID)},
        },
    )
    assert created.status == 201
    v2 = created.body
    assert v2["id"] != v1["id"]
    # The seed already holds v1 (published) and v2 (draft) for this spec, so
    # the new version is numbered 3 — the point is that it is a distinct
    # resource and version 1 is untouched.
    assert v2["version"] == 3
    assert v2["lifecycleStatus"] == "draft"
    after = call("GET", _pattern(str(PATTERN_PUBLISHED_ID))).body
    assert after["contentSha256"] == v1["contentSha256"]
    assert after["lifecycleStatus"] == "published"


def test_service_catalog__retiring_referenced_pattern__rejected_409() -> None:
    """Scenario: Retiring a referenced version is rejected."""
    refused = call(
        "PATCH",
        _pattern(str(PATTERN_PUBLISHED_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert str(SPEC_CFS_ACTIVE_ID) in refused.body["message"], "names ss-1"
    state = call("GET", _pattern(str(PATTERN_PUBLISHED_ID))).body
    assert state["lifecycleStatus"] == "published"


# ---------------------------------------------------------------------------
# Requirement: Only published patterns may be referenced
# ---------------------------------------------------------------------------


def test_service_catalog__attach_draft_pattern__rejected_400() -> None:
    """Scenario: Referencing a draft pattern is rejected."""
    refused = call(
        "PUT",
        f"{_spec(str(SPEC_CFS_ACTIVE_ID))}/fulfillmentPatternRef",
        json_body={"id": str(PATTERN_DRAFT_ID)},
    )
    _assert_tmf_error(refused, 400)
    read = call("GET", _spec(str(SPEC_CFS_ACTIVE_ID))).body
    assert read["fulfillmentPatternRef"]["id"] == str(PATTERN_PUBLISHED_ID)


# ---------------------------------------------------------------------------
# Requirement: Pattern changes are published as events
# ---------------------------------------------------------------------------


def test_service_catalog__publication__publishes_event() -> None:
    """Scenario: Publication publishes an event."""
    created = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-publish-event"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": _act1_steps(),
        },
    )
    pid = created.body["id"]
    call(
        "PATCH",
        _pattern(pid),
        json_body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    call(
        "POST",
        f"{_pattern(pid)}/dryRun",
        json_body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(PSV_ID),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}],
            }
        },
    )
    published = call(
        "PATCH",
        _pattern(pid),
        headers={"X-Correlation-Id": "corr-2"},
        json_body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    assert published.status == 200
    # The draft→test move published one event too; the publication leg is the
    # one carrying state `published`.
    envelopes = [
        e
        for e in published_envelopes()
        if e["data"]["event"]["fulfillmentPattern"]["lifecycleStatus"] == "published"
    ]
    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert (
        envelope["type"] == "galaxy.service-catalog.FulfillmentPatternStateChangeEvent"
    )
    assert envelope["subject"] == pid
    assert envelope["correlationid"] == "corr-2"
    assert "orderid" not in envelope
    payload = envelope["data"]["event"]["fulfillmentPattern"]
    assert payload["serviceSpecificationId"] == str(SPEC_RFS_ACTIVE_ID)
    assert payload["versionNumber"] == 1
    assert payload["lifecycleStatus"] == "published"


def test_service_catalog__rejected_publication__publishes_nothing() -> None:
    """Scenario: Rejected publication publishes nothing."""
    refused = call(
        "PATCH",
        _pattern(str(PATTERN_DRAFT_ID)),
        json_body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert published_envelopes() == []


# ---------------------------------------------------------------------------
# Requirement: Step kinds carry the fields their kind requires (API leg)
# ---------------------------------------------------------------------------


def test_service_catalog__broken_pattern__phase_ordered_errors() -> None:
    """A broken version returns phase-ordered ``errors[]`` (contract shape)."""
    refused = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-broken-pattern"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": [
                {
                    "id": "a",
                    "kind": "callSystem",
                    "system": "oso",
                    "operation": "createDesign",
                    "completionMode": "callback",
                    "dependsOn": ["b"],
                    "timeout": "P1D",
                },
                {
                    "id": "b",
                    "kind": "callSystem",
                    "system": "oso",
                    "operation": "other",
                    "completionMode": "callback",
                    "dependsOn": ["a"],
                    "retryPolicy": {
                        "maxAttempts": 1,
                        "initialInterval": "PT1S",
                        "backoffCoefficient": 1,
                        "maxInterval": "PT1S",
                    },
                    "timeout": "P1D",
                },
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidPattern"
    assert refused.body["@type"] == "PatternValidationError"
    codes = [error["code"] for error in refused.body["errors"]]
    # Phase 2 (step completeness: MissingRetryPolicy) precedes phase 4 (cycle).
    assert "MissingRetryPolicy" in codes
    assert "CyclicDependency" not in codes, "only the first failing phase is reported"


def test_service_catalog__unknown_system__rejected_400_naming() -> None:
    """Scenario: Pattern references an unknown target."""
    refused = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-unknown-system"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": [
                {
                    "id": "design",
                    "kind": "callSystem",
                    "system": "nosuchsystem",
                    "operation": "createDesign",
                    "completionMode": "callback",
                    "dependsOn": [],
                    "retryPolicy": {
                        "maxAttempts": 1,
                        "initialInterval": "PT1S",
                        "backoffCoefficient": 1,
                        "maxInterval": "PT1S",
                    },
                    "timeout": "P1D",
                    "ponr": False,
                }
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidPattern"
    assert "nosuchsystem" in refused.body["message"]


# ---------------------------------------------------------------------------
# Requirement: Catalog mutations require the service-designer role
# ---------------------------------------------------------------------------


def test_service_catalog__authorization__caller_without_role_forbidden_403() -> None:
    """Scenario: Caller without the role is forbidden (Cedar deny)."""
    before = _collection_count(SPECS)
    set_policy(decision="EXPLICIT_DENY")
    _assert_tmf_error(
        call(
            "POST",
            SPECS,
            headers={"Idempotency-Key": "key-denied"},
            json_body={"name": "Denied Spec", "serviceRole": "CFS"},
        ),
        403,
    )
    assert _collection_count(SPECS) == before, "a denied mutation changes nothing"


def test_service_catalog__authorization__missing_token_401() -> None:
    """Scenario: Unauthenticated caller."""
    before_rules = _collection_count(RULES)
    _assert_tmf_error(
        call(
            "POST",
            RULES,
            headers={"Authorization": None, "Idempotency-Key": "key-no-token"},
            json_body={
                "productSpecificationVersionId": str(PSV_ID),
                "targets": [
                    {
                        "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                        "serviceRole": "CFS",
                        "multiplicity": "perSite",
                    }
                ],
            },
        ),
        401,
    )
    _assert_tmf_error(call("GET", SPECS, headers={"Authorization": None}), 401)
    _assert_tmf_error(
        call(
            "POST",
            f"{_pattern(str(PATTERN_DRAFT_ID))}/dryRun",
            headers={"Authorization": None},
            json_body={
                "sampleOrderItem": {
                    "productSpecificationVersionId": str(PSV_ID),
                    "sites": [{"id": "site-A"}],
                }
            },
        ),
        401,
    )
    assert _collection_count(RULES) == before_rules, "nothing is created"


def test_service_catalog__authorization__service_designer_authorized_201() -> None:
    """Scenario: Service designer is authorized."""
    created = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-authorized"},
        json_body={"name": "Authorized Spec", "serviceRole": "CFS"},
    )
    assert created.status == 201


def test_service_catalog__authorization__any_authenticated_caller_can_read() -> None:
    """Scenario: Any authenticated caller can read (PM role, no policy call)."""
    from service_catalog_wsgi import PM_CALLER

    set_caller(PM_CALLER)
    page = call("GET", SPECS)
    assert page.status == 200
    assert isinstance(page.body, list)


def test_service_catalog__policy_unavailable__fails_closed_503() -> None:
    """A mutation with the policy service unavailable fails closed (503)."""
    before = _collection_count(SPECS)
    set_policy(raises=RuntimeError("VP timeout"))
    _assert_tmf_error(
        call(
            "POST",
            SPECS,
            headers={"Idempotency-Key": "key-vp-outage"},
            json_body={"name": "Outage Spec", "serviceRole": "CFS"},
        ),
        503,
    )
    assert _collection_count(SPECS) == before, "fail closed — nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Duplicate creation requests return the original result
# ---------------------------------------------------------------------------


def test_service_catalog__idempotency__same_key_returns_original_result() -> None:
    """Scenario: Re-submission with the same key (specifications)."""
    payload = {"name": "Idempotent Spec", "serviceRole": "CFS"}
    first = call("POST", SPECS, headers={"Idempotency-Key": "key-1"}, json_body=payload)
    assert first.status == 201
    original_id = first.body["id"]
    replay = call(
        "POST", SPECS, headers={"Idempotency-Key": "key-1"}, json_body=payload
    )
    assert replay.status == 201, "the original result is returned"
    assert replay.body["id"] == original_id, "the same resource id"
    matches = [
        item
        for item in call("GET", f"{SPECS}?name=Idempotent%20Spec&limit=1000").body
        if item["name"] == "Idempotent Spec"
    ]
    assert len(matches) == 1


def test_service_catalog__idempotency__different_keys_create_separate() -> None:
    """Scenario: Different keys create separate resources."""
    payload = {"name": "Twin Spec", "serviceRole": "CFS"}
    first = call("POST", SPECS, headers={"Idempotency-Key": "key-a"}, json_body=payload)
    second = call(
        "POST", SPECS, headers={"Idempotency-Key": "key-b"}, json_body=payload
    )
    assert first.status == 201
    assert second.status == 201
    assert first.body["id"] != second.body["id"]


def test_service_catalog__idempotency__pattern_same_key() -> None:
    """Scenario: Re-submission with the same key (patterns)."""
    payload = {
        "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
        "dslVersion": "1.0",
        "steps": _act1_steps(),
    }
    first = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-pattern-1"},
        json_body=payload,
    )
    assert first.status == 201
    replay = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-pattern-1"},
        json_body=payload,
    )
    assert replay.status == 201
    assert replay.body["id"] == first.body["id"]
    second = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-pattern-2"},
        json_body=payload,
    )
    assert second.status == 201
    assert second.body["id"] != first.body["id"]
    assert second.body["version"] == 2


def test_service_catalog__idempotency__missing_key_on_create_400() -> None:
    """A creation command without its required Idempotency-Key is a 400."""
    result = call(
        "POST", SPECS, json_body={"name": "No Key Spec", "serviceRole": "CFS"}
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"
    result = call(
        "POST",
        RULES,
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                }
            ],
        },
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


# ---------------------------------------------------------------------------
# Threat-model mitigations: T1 (closed bodies), upstream failure (D4),
# per-site multiplicity, and the evaluation outcomes.
# ---------------------------------------------------------------------------


def test_service_catalog__merge_patch_allowlist__unknown_key_400() -> None:
    """T1: an unknown/immutable key is a 400 naming the key, in every state."""
    for key, value in (("serviceRole", "RFS"), ("version", 99), ("fulfillable", True)):
        on_draft = call(
            "PATCH",
            _spec(str(SPEC_DRAFT_ID)),
            json_body={key: value},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(on_draft, 400)
        assert key in on_draft.body["message"], "the message names the offending key"
        on_active = call(
            "PATCH",
            _spec(str(SPEC_CFS_ACTIVE_ID)),
            json_body={key: value},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(on_active, 400)  # 400, never the state-based 409
        assert key in on_active.body["message"]
    # The create payload is closed too: lifecycleStatus on create → 400.
    refused = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "key-create-lifecycle"},
        json_body={
            "name": "Closed Payload",
            "serviceRole": "CFS",
            "lifecycleStatus": "draft",
        },
    )
    _assert_tmf_error(refused, 400)
    assert "lifecycleStatus" in refused.body["message"]


def test_service_catalog__upstream_failure__503_without_storing() -> None:
    """D4: a product-catalog outage blocks the rule save with 503, nothing stored."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    before = _collection_count(RULES)
    # The real client maps every transport/5xx failure to this TMF error; the
    # port fake raises exactly what the client would raise.
    set_product_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="product-catalog is unavailable (connection refused)",
        )
    )
    refused = call(
        "POST",
        RULES,
        headers={"Idempotency-Key": "key-upstream-down"},
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "targets": [
                {
                    "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                    "serviceRole": "CFS",
                    "multiplicity": "perSite",
                }
            ],
        },
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert _collection_count(RULES) == before, "nothing is stored"
    # Reads are unaffected.
    assert call("GET", RULES).status == 200


def test_service_catalog__evaluation_per_site_multiplicity() -> None:
    """Scenario: Per-site target expands per site."""
    result = call(
        "POST",
        EVALUATE,
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "characteristics": {"bandwidthMbps": 500},
            "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
        },
    )
    assert result.status == 200
    cfs = [
        item
        for item in result.body["results"]
        if item["serviceSpecificationId"] == str(SPEC_CFS_ACTIVE_ID)
    ]
    rfs = [
        item
        for item in result.body["results"]
        if item["serviceSpecificationId"] == str(SPEC_RFS_ACTIVE_ID)
    ]
    assert len(cfs) == 3
    assert [item["siteId"] for item in cfs] == ["site-A", "site-B", "site-C"]
    assert len(rfs) == 1
    assert rfs[0]["siteId"] is None


def test_service_catalog__evaluation_no_active_rule__200() -> None:
    """``NO_ACTIVE_RULE`` is a 200 outcome, not an error."""
    result = call(
        "POST",
        EVALUATE,
        json_body={"productSpecificationVersionId": str(uuid.uuid4())},
    )
    assert result.status == 200
    assert result.body["outcome"] == "NO_ACTIVE_RULE"
    assert result.body["results"] == []


def test_service_catalog__evaluation_bounds__400() -> None:
    """TM-SC-2: over-limit evaluation input is a 400 InvalidInput."""
    refused = call(
        "POST",
        EVALUATE,
        json_body={
            "productSpecificationVersionId": str(PSV_ID),
            "sites": [{"id": f"site-{i}"} for i in range(101)],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"


def test_service_catalog__pattern_secret_shaped_value__rejected_400() -> None:
    """TM-SC-1: a secret-shaped parameter value is rejected; the value is never echoed."""
    secret = "AKIAIOSFODNN7EXAMPLE"
    refused = call(
        "POST",
        PATTERNS,
        headers={"Idempotency-Key": "key-secret-pattern"},
        json_body={
            "serviceSpecification": {"id": str(SPEC_RFS_ACTIVE_ID)},
            "dslVersion": "1.0",
            "steps": [
                {
                    "id": "design",
                    "kind": "callSystem",
                    "system": "oso",
                    "operation": "createDesign",
                    "completionMode": "callback",
                    "dependsOn": [],
                    "retryPolicy": {
                        "maxAttempts": 1,
                        "initialInterval": "PT1S",
                        "backoffCoefficient": 1,
                        "maxInterval": "PT1S",
                    },
                    "timeout": "P1D",
                    "ponr": False,
                    "parameters": {"apiKey": secret},
                }
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidPattern"
    assert "SecretShapedValue" in refused.body["message"] or any(
        error["code"] == "SecretShapedValue" for error in refused.body.get("errors", [])
    )
    assert secret not in json.dumps(refused.body), "the value is never echoed"


def test_service_catalog__non_uuid_product_spec_id__400_without_upstream_call() -> None:
    """TM-SC-3: a dot-segment / non-UUID product spec id never reaches upstream."""
    calls_before = len(catalog_calls())
    for bad_id in ("..", "ps-does-not-exist", str(uuid.uuid4()) + "x"):
        refused = call(
            "POST",
            RULES,
            headers={"Idempotency-Key": f"key-bad-id-{bad_id}"},
            json_body={
                "productSpecificationVersionId": bad_id,
                "targets": [
                    {
                        "serviceSpecificationId": str(SPEC_CFS_ACTIVE_ID),
                        "serviceRole": "CFS",
                        "multiplicity": "perSite",
                    }
                ],
            },
        )
        _assert_tmf_error(refused, 400)
    assert len(catalog_calls()) == calls_before, "no upstream call was made"


def test_service_catalog__correlation_id__invalid_replaced_not_echoed() -> None:
    """An invalid X-Correlation-Id is replaced with a generated one."""
    result = call("GET", SPECS, headers={"X-Correlation-Id": "bad id with spaces!"})
    assert result.status == 200
    echoed = result.headers.get("x-correlation-id", "")
    assert echoed
    import re

    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", echoed)
    assert echoed != "bad id with spaces!"


# ===========================================================================
# Reference data (add-reference-data-management) — the pinned deterministic
# cases from design › Test design hooks and the threat-model verification
# items (V-1/V-2/V-3, F-1/F-2/F-3). Each maps to a spec-delta scenario of
# service-catalog › the ten reference-data requirements (see
# factory/test-report.md traceability). This is the exact mirror of the
# product-catalog section under the service-catalog API (fixed types
# milestoneCode/jeopardyCode).
# ===========================================================================

RD = f"{BASE}/referenceData"


def _rd(id_: str) -> str:
    return f"{RD}/{id_}"


def _create_rd(
    code: str = "UNDERLAY_SLIP",
    type_: str = "jeopardyCode",
    name: str = "Underlay connectivity slipping past committed date",
    key: str | None = None,
    **extra: object,
):
    """A create call with a per-test idempotency key (the contract requires one)."""
    body: dict[str, object] = {"type": type_, "code": code, "name": name, **extra}
    return call(
        "POST",
        RD,
        headers={"Idempotency-Key": key or f"key-rd-{type_}-{code}"},
        json_body=body,
    )


def _rd_count() -> int:
    result = call("GET", RD)
    assert result.status == 200
    return int(result.headers["x-total-count"])


def _outbox_rows() -> list[dict]:
    return reference_dsql().outbox


# ---------------------------------------------------------------------------
# Requirement: Reference data entries follow TMF630 conventions
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__create_and_retrieve__201_location_and_read_back() -> (
    None
):
    """Scenario: Create and retrieve a jeopardy code."""
    created = _create_rd()
    assert created.status == 201, created.body
    assert created.headers.get("location", "").endswith(created.body["id"])
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "ReferenceData"
    assert body["type"] == "jeopardyCode" and body["code"] == "UNDERLAY_SLIP"
    assert body["status"] == "active", "status omitted on create → starts active"
    read_back = call("GET", _rd(body["id"]))
    assert read_back.status == 200
    assert read_back.body["id"] == body["id"]
    assert read_back.body["code"] == "UNDERLAY_SLIP"


def test_service_catalog__reference_data__collection_filterable_by_type_and_status() -> (
    None
):
    """Scenario: Collection is filterable by type and status."""
    _create_rd(type_="milestoneCode", code="DESIGN_APPROVED", name="Design approved")
    retired = _create_rd(
        type_="jeopardyCode", code="UNDERLAY_SLIP", name="Underlay slip"
    )
    assert retired.status == 201
    patch = call(
        "PATCH",
        _rd(retired.body["id"]),
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    assert patch.status == 200

    jeopardy = call("GET", f"{RD}?type=jeopardyCode")
    assert jeopardy.status == 200
    assert jeopardy.body, "the jeopardyCode entry is returned"
    assert all(item["type"] == "jeopardyCode" for item in jeopardy.body)
    assert jeopardy.headers["x-total-count"] == "1", (
        "X-Total-Count is the FILTERED total"
    )

    retired_view = call("GET", f"{RD}?status=retired")
    assert retired_view.status == 200
    assert [item["code"] for item in retired_view.body] == ["UNDERLAY_SLIP"]

    combined = call("GET", f"{RD}?type=jeopardyCode&status=active")
    assert combined.status == 200
    assert combined.body == [], "AND-combined filters exclude the retired jeopardy code"


def test_service_catalog__reference_data__unknown_id_returns_tmf_404() -> None:
    """Scenario: Unknown reference data id returns a TMF 404."""
    _assert_tmf_error(call("GET", _rd("rd-does-not-exist")), 404)
    # A malformed (non-UUID) id is also a 404 — no information leak (I-2).
    _assert_tmf_error(call("GET", _rd("not-a-uuid")), 404)


# ---------------------------------------------------------------------------
# Requirement: Reference data entry shape and patchable fields
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__attributes_stored_and_readable() -> None:
    """Scenario: Attributes are stored and readable (value shapes preserved)."""
    created = _create_rd(attributes={"severity": "high", "autoNotify": True})
    assert created.status == 201
    read_back = call("GET", _rd(created.body["id"]))
    assert read_back.status == 200
    assert read_back.body["attributes"] == {"severity": "high", "autoNotify": True}
    assert read_back.body["attributes"]["autoNotify"] is True, "boolean stays boolean"
    assert isinstance(read_back.body["attributes"]["severity"], str)


def test_service_catalog__reference_data__patching_code_or_type_refused() -> None:
    """Scenario: Patching code or type is refused (400, stored value unchanged)."""
    created = _create_rd(
        type_="milestoneCode", code="DESIGN_APPROVED", name="Design approved"
    )
    assert created.status == 201
    for key, value in (("code", "DESIGN_OK"), ("type", "jeopardyCode")):
        refused = call(
            "PATCH",
            _rd(created.body["id"]),
            json_body={key: value},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(refused, 400)
        assert key in refused.body["message"], "the 400 names the immutable key"
    stored = call("GET", _rd(created.body["id"])).body
    assert stored["code"] == "DESIGN_APPROVED" and stored["type"] == "milestoneCode"


def test_service_catalog__reference_data__create_with_status_or_id_rejected_400() -> (
    None
):
    """Mass assignment (T-2): a create carrying status/id/href is a 400 naming the key."""
    for key in ("status", "id", "href", "createdAt"):
        refused = _create_rd(**{key: "active" if key == "status" else "smuggled"})
        _assert_tmf_error(refused, 400)
        assert key in refused.body["message"], f"the 400 names '{key}'"
    assert _rd_count() == 0, "nothing is stored"


def test_service_catalog__reference_data__patch_null_value_400() -> None:
    """An explicit null patch value is a 400 naming the key (no partial-delete)."""
    created = _create_rd()
    assert created.status == 201
    refused = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"description": None},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert "description" in refused.body["message"]


# ---------------------------------------------------------------------------
# Requirement: Reference data types are fixed and validated
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__unknown_type_rejected() -> None:
    """Scenario: Unknown type is rejected (400 naming reasonCode, nothing stored)."""
    refused = _create_rd(type_="reasonCode", code="UNDERLAY_SLIP", name="Underlay slip")
    _assert_tmf_error(refused, 400)
    assert "reasonCode" in refused.body["message"]
    assert _rd_count() == 0


def test_service_catalog__reference_data__missing_type_rejected() -> None:
    """Scenario: Missing type is rejected (400, nothing stored)."""
    refused = call(
        "POST",
        RD,
        headers={"Idempotency-Key": "key-rd-no-type"},
        json_body={"code": "UNDERLAY_SLIP", "name": "Underlay slip"},
    )
    _assert_tmf_error(refused, 400)
    assert _rd_count() == 0


# ---------------------------------------------------------------------------
# Requirement: Catch-all reference values are not permitted (OM-CAT-19)
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__generic_jeopardy_code_rejected() -> None:
    """Scenario: A generic jeopardy code is rejected (400 naming UNKNOWN)."""
    refused = _create_rd(type_="jeopardyCode", code="UNKNOWN", name="Unknown delay")
    _assert_tmf_error(refused, 400)
    assert "UNKNOWN" in refused.body["message"]
    assert _rd_count() == 0
    assert _outbox_rows() == [], "a rejected create publishes nothing"


def test_service_catalog__reference_data__catchall_milestone_name_rejected() -> None:
    """Scenario: A catch-all milestone name is rejected (400 naming Other)."""
    refused = _create_rd(type_="milestoneCode", code="M-42", name="Other")
    _assert_tmf_error(refused, 400)
    assert "Other" in refused.body["message"]
    assert _rd_count() == 0


def test_service_catalog__reference_data__patch_catchall_name_refused() -> None:
    """Scenario: A patch introducing a catch-all name is refused (stored name unchanged)."""
    created = _create_rd(name="Underlay Slip")
    assert created.status == 201
    rows_before = len(_outbox_rows())  # the create's own event row
    refused = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"name": "Various"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert "Various" in refused.body["message"]
    stored = call("GET", _rd(created.body["id"])).body
    assert stored["name"] == "Underlay Slip", "the stored name is unchanged"
    assert len(_outbox_rows()) == rows_before, "a refused patch publishes nothing"


def test_service_catalog__reference_data__catchall_unicode_variants_rejected() -> None:
    """F-1 (V-2): the comparison normalizes — fullwidth, zero-width and padded
    variants of reserved tokens are rejected; stored values stay untouched."""
    variants = [
        ("jeopardyCode", "Ｕｎｋｎｏｗｎ", "Fullwidth Unknown code"),  # fullwidth
        ("milestoneCode", "M-42", "Gen\u200beric"),  # zero-width space in the name
        ("milestoneCode", "M-43", " Generic "),  # padded
        ("milestoneCode", "M-44", "n/a"),  # case variant of a reserved token
    ]
    for type_, code, name in variants:
        refused = _create_rd(type_=type_, code=code, name=name, key=f"key-rd-f1-{code}")
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
    assert _rd_count() == 0, "nothing is stored"


# ---------------------------------------------------------------------------
# Requirement: Reference data codes are unique within a type
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__duplicate_code_within_type_conflict() -> None:
    """Scenario: Duplicate code within a type is a conflict (409 naming the entry)."""
    first = _create_rd(
        type_="milestoneCode", code="CONSTRUCTION_START", name="Construction start"
    )
    assert first.status == 201
    duplicate = _create_rd(
        type_="milestoneCode",
        code="CONSTRUCTION_START",
        name="Another name",
        key="key-rd-dup",
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body["reason"] == "StateConflict"
    assert first.body["id"] in duplicate.body["message"], "names the existing entry"
    assert _rd_count() == 1, "no second entry is created"


def test_service_catalog__reference_data__same_code_under_another_type_accepted() -> (
    None
):
    """Scenario: The same code under another type is accepted (201, both exist)."""
    first = _create_rd(
        type_="milestoneCode", code="CONSTRUCTION_START", name="Construction start"
    )
    assert first.status == 201
    second = _create_rd(
        type_="jeopardyCode", code="CONSTRUCTION_START", name="Construction slip"
    )
    assert second.status == 201, second.body
    assert _rd_count() == 2


def test_service_catalog__reference_data__case_sensitive_uniqueness_pair() -> None:
    """Design › Test design hooks: uniqueness is case-SENSITIVE — ACME + acme both 201."""
    upper = _create_rd(
        type_="jeopardyCode", code="ACME", name="Acme Upper", key="key-rd-acme-u"
    )
    lower = _create_rd(
        type_="jeopardyCode", code="acme", name="Acme Lower", key="key-rd-acme-l"
    )
    assert upper.status == 201 and lower.status == 201, (
        "both stored — case-sensitive UNIQUE"
    )
    assert _rd_count() == 2


# ---------------------------------------------------------------------------
# Requirement: Reference data entries are retired, never deleted
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__retirement_succeeds_and_stays_readable() -> (
    None
):
    """Scenario: Retirement succeeds and the entry stays readable."""
    created = _create_rd(
        type_="jeopardyCode", code="UNDERLAY_SLIP", name="Underlay slip"
    )
    assert created.status == 201
    retired = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    assert retired.status == 200
    assert retired.body["status"] == "retired"
    read_back = call("GET", _rd(created.body["id"]))
    assert read_back.status == 200 and read_back.body["status"] == "retired"
    unfiltered = call("GET", RD)
    assert created.body["id"] in [item["id"] for item in unfiltered.body]
    active_only = call("GET", f"{RD}?status=active")
    assert created.body["id"] not in [item["id"] for item in active_only.body]


def test_service_catalog__reference_data__reactivating_a_retired_entry_is_refused() -> (
    None
):
    """Scenario: Reactivating a retired entry is refused (409, state unchanged)."""
    created = _create_rd()
    assert created.status == 201
    retired = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    assert retired.status == 200
    events_before = len(published_envelopes())
    reactivated = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"status": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(reactivated, 409)
    assert reactivated.body["reason"] == "StateConflict"
    assert call("GET", _rd(created.body["id"])).body["status"] == "retired"
    assert len(published_envelopes()) == events_before, "no event for the refusal"


def test_service_catalog__reference_data__no_op_status_reapply_200_no_event() -> None:
    """Design › State machine: re-applying the current status is a 200 no-op, no event."""
    created = _create_rd()
    assert created.status == 201
    events_after_create = len(published_envelopes())

    noop_active = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"status": "active"},
        content_type="application/merge-patch+json",
    )
    assert noop_active.status == 200
    assert noop_active.body["status"] == "active"

    call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    events_after_retire = len(published_envelopes())
    assert events_after_retire == events_after_create + 1

    noop_retired = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    assert noop_retired.status == 200
    assert noop_retired.body["status"] == "retired"
    assert len(published_envelopes()) == events_after_retire, "no second event"


# ---------------------------------------------------------------------------
# Requirement: Reference data changes are published as events
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__creation_publishes_event() -> None:
    """Scenario: Creation publishes an event (exactly one, subject = entry id)."""
    created = _create_rd(type_="jeopardyCode", code="PERMIT_DELAY", name="Permit delay")
    assert created.status == 201
    envelopes = published_envelopes()
    assert len(envelopes) == 1, "exactly one event per accepted create"
    envelope = envelopes[0]
    assert envelope["type"] == "galaxy.service-catalog.ReferenceDataStateChangeEvent"
    assert envelope["subject"] == created.body["id"]
    assert envelope["correlationid"], "the correlationid extension is carried"
    assert "orderid" not in envelope, "a non-order event carries no orderid"
    payload = envelope["data"]["event"]["referenceData"]
    assert payload["type"] == "jeopardyCode"
    assert payload["code"] == "PERMIT_DELAY"
    assert payload["status"] == "active"
    # The outbox row was written in the same transaction as the INSERT.
    rows = _outbox_rows()
    assert len(rows) == 1
    assert rows[0]["id"] == envelope["id"]


def test_service_catalog__reference_data__retirement_publishes_event() -> None:
    """Scenario: Retirement publishes an event (payload reports the new status)."""
    created = _create_rd()
    assert created.status == 201
    retired = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    assert retired.status == 200
    envelopes = published_envelopes()
    retire_events = [
        e
        for e in envelopes
        if e["data"]["event"]["referenceData"]["status"] == "retired"
    ]
    assert len(retire_events) == 1
    payload = retire_events[0]["data"]["event"]["referenceData"]
    assert payload["type"] == "jeopardyCode" and payload["code"] == "UNDERLAY_SLIP"


def test_service_catalog__reference_data__rejected_create_publishes_no_event() -> None:
    """Scenario: A rejected create publishes no event."""
    first = _create_rd(
        type_="milestoneCode", code="CONSTRUCTION_START", name="Construction start"
    )
    assert first.status == 201
    envelopes_before = len(published_envelopes())
    rows_before = len(_outbox_rows())
    duplicate = _create_rd(
        type_="milestoneCode",
        code="CONSTRUCTION_START",
        name="Construction start at the site",
        key="key-rd-rej",
    )
    _assert_tmf_error(duplicate, 409)
    assert len(published_envelopes()) == envelopes_before
    assert len(_outbox_rows()) == rows_before, "no outbox row for the rejection"


def test_service_catalog__reference_data__content_only_patch_publishes_nothing() -> (
    None
):
    """A content edit (name/description/attributes) publishes no event."""
    created = _create_rd(name="Underlay Slip")
    assert created.status == 201
    envelopes_before = len(published_envelopes())
    rows_before = len(_outbox_rows())
    edited = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"name": "Underlay Slip (revised)", "description": "Renamed."},
        content_type="application/merge-patch+json",
    )
    assert edited.status == 200
    assert edited.body["name"] == "Underlay Slip (revised)"
    assert len(published_envelopes()) == envelopes_before
    assert len(_outbox_rows()) == rows_before


# ---------------------------------------------------------------------------
# Requirement: Reference data mutations require the order-operations or admin role
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__caller_without_role_forbidden_403() -> None:
    """Scenario: A caller without the role is forbidden (Cedar deny → 403)."""
    before = _rd_count()
    set_policy(decision="EXPLICIT_DENY")
    _assert_tmf_error(_create_rd(key="key-rd-denied"), 403)
    _assert_tmf_error(
        call(
            "PATCH",
            _rd("5a1c2d3e-0000-4000-8000-000000000001"),
            json_body={"status": "retired"},
            content_type="application/merge-patch+json",
        ),
        403,
    )
    assert _rd_count() == before, "a denied mutation changes nothing"
    assert published_envelopes() == [], "a denied mutation publishes nothing"


def test_service_catalog__reference_data__unauthenticated_caller_401_every_route() -> (
    None
):
    """Scenario: An unauthenticated caller is unauthorized (401 on every route)."""
    before = _rd_count()
    _assert_tmf_error(
        call(
            "POST",
            RD,
            headers={"Authorization": None, "Idempotency-Key": "key-rd-noauth"},
            json_body={
                "type": "jeopardyCode",
                "code": "UNDERLAY_SLIP",
                "name": "Underlay slip",
            },
        ),
        401,
    )
    _assert_tmf_error(call("GET", RD, headers={"Authorization": None}), 401)
    _assert_tmf_error(
        call(
            "GET",
            _rd("5a1c2d3e-0000-4000-8000-000000000001"),
            headers={"Authorization": None},
        ),
        401,
    )
    _assert_tmf_error(
        call(
            "PATCH",
            _rd("5a1c2d3e-0000-4000-8000-000000000001"),
            headers={"Authorization": None},
            json_body={"status": "retired"},
            content_type="application/merge-patch+json",
        ),
        401,
    )
    assert _rd_count() == before, "nothing is created"


def test_service_catalog__reference_data__order_operations_authorized_201() -> None:
    """Scenario: Order operations is authorized (the harness policy fake allows)."""
    created = _create_rd(key="key-rd-authorized")
    assert created.status == 201
    assert created.body["status"] == "active"


def test_service_catalog__reference_data__any_authenticated_caller_can_read() -> None:
    """Scenario: Any authenticated caller can read (a PM caller, no Cedar call)."""
    _create_rd()
    set_caller(PM_CALLER)
    listed = call("GET", RD)
    assert listed.status == 200, "reads need a valid token only (no Cedar call)"
    assert listed.body


def test_service_catalog__reference_data__policy_unavailable_fails_closed_503() -> None:
    """E-2/D-3: a VP outage on a mutation fails closed (503, nothing stored)."""
    before = _rd_count()
    set_policy(raises=RuntimeError("VP timeout"))
    _assert_tmf_error(_create_rd(key="key-rd-vp-outage"), 503)
    assert _rd_count() == before, "fail closed — nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Reference data creation is idempotent
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__idempotency_replay_returns_original_result() -> (
    None
):
    """Scenario: Re-submission with the same key returns the original result."""
    payload = {"type": "jeopardyCode", "code": "UNDERLAY_SLIP", "name": "Underlay slip"}
    first = call(
        "POST", RD, headers={"Idempotency-Key": "key-rd-idem"}, json_body=payload
    )
    assert first.status == 201
    replay = call(
        "POST", RD, headers={"Idempotency-Key": "key-rd-idem"}, json_body=payload
    )
    assert replay.status == 201, "the original result is returned"
    assert replay.body["id"] == first.body["id"], "the same resource id"
    assert _rd_count() == 1, "exactly one entry exists for that request"
    assert len(published_envelopes()) == 1, "the replay publishes no second event"


def test_service_catalog__reference_data__different_keys_conflicting_codes_conflict() -> (
    None
):
    """Scenario: Different keys with conflicting codes conflict (409)."""
    first = call(
        "POST",
        RD,
        headers={"Idempotency-Key": "key-rd-k1"},
        json_body={
            "type": "milestoneCode",
            "code": "DESIGN_APPROVED",
            "name": "Design approved",
        },
    )
    assert first.status == 201
    second = call(
        "POST",
        RD,
        headers={"Idempotency-Key": "key-rd-k2"},
        json_body={
            "type": "milestoneCode",
            "code": "DESIGN_APPROVED",
            "name": "Design approved",
        },
    )
    _assert_tmf_error(second, 409)
    assert _rd_count() == 1, "no second entry is created"


def test_service_catalog__reference_data__missing_idempotency_key_400() -> None:
    """§8.2: a create without an Idempotency-Key is a 400 MissingIdempotencyKey."""
    refused = call(
        "POST",
        RD,
        json_body={
            "type": "jeopardyCode",
            "code": "UNDERLAY_SLIP",
            "name": "Underlay slip",
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "MissingIdempotencyKey"
    assert _rd_count() == 0


# ---------------------------------------------------------------------------
# V-1 (T-4): retire-never-delete is structural — no DELETE route exists
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__delete_and_put_answer_404() -> None:
    """V-1: DELETE/PUT and any other method on /referenceData[/{id}] → TMF 404."""
    created = _create_rd()
    assert created.status == 201
    _assert_tmf_error(call("DELETE", RD), 404)
    _assert_tmf_error(call("DELETE", _rd(created.body["id"])), 404)
    _assert_tmf_error(call("PUT", _rd(created.body["id"])), 404)
    _assert_tmf_error(call("PUT", RD), 404)
    # The entry is still there — retire-never-delete.
    assert call("GET", _rd(created.body["id"])).status == 200


# ---------------------------------------------------------------------------
# F-2 / F-3 pins: bounds and code charset
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__description_over_2000_400() -> None:
    """F-2: a description longer than 2000 characters is a 400."""
    refused = _create_rd(description="d" * 2001)
    _assert_tmf_error(refused, 400)
    assert "description" in refused.body["message"]
    assert _rd_count() == 0
    # At the bound it is accepted.
    accepted = _create_rd(description="d" * 2000, key="key-rd-desc-bound")
    assert accepted.status == 201


def test_service_catalog__reference_data__attributes_over_16kb_400() -> None:
    """F-2: serialized attributes beyond 16384 bytes are a 400 naming the field."""
    big = {"blob": "x" * 16384}
    refused = _create_rd(attributes=big)
    _assert_tmf_error(refused, 400)
    assert "attributes" in refused.body["message"]
    assert _rd_count() == 0


def test_service_catalog__reference_data__code_charset_violation_400() -> None:
    """F-3: a code outside ^[A-Za-z0-9._-]{1,128}$ is a 400."""
    for index, bad in enumerate(
        ("<script>", "UNDERLAY SLIP", "UNDERLAY;DROP", "a" * 129)
    ):
        refused = _create_rd(code=bad, key=f"key-rd-charset-bad-{index}")
        _assert_tmf_error(refused, 400)
    assert _rd_count() == 0
    # The pinned charset accepts the spec-scenario codes.
    for good in ("UNDERLAY_SLIP", "CONSTRUCTION_START", "M.42", "design-approved_1"):
        accepted = _create_rd(code=good, key=f"key-rd-charset-ok-{good}")
        assert accepted.status == 201, accepted.body


# ---------------------------------------------------------------------------
# TMF630 conventions on the referenceData surface: paging + fields=
# ---------------------------------------------------------------------------


def test_service_catalog__reference_data__paging_headers_under_filters() -> None:
    """X-Total-Count is the FILTERED total; X-Result-Count is the page size."""
    _create_rd(type_="milestoneCode", code="M1", name="Milestone One")
    _create_rd(type_="milestoneCode", code="M2", name="Milestone Two")
    _create_rd(type_="jeopardyCode", code="J1", name="Jeopardy One")

    page = call("GET", f"{RD}?type=milestoneCode&limit=1&offset=0")
    assert page.status == 200
    assert page.headers["x-total-count"] == "2", (
        "the filtered total, not the whole collection"
    )
    assert page.headers["x-result-count"] == "1"
    assert len(page.body) == 1

    second = call("GET", f"{RD}?type=milestoneCode&limit=1&offset=1")
    assert second.status == 200
    assert second.headers["x-total-count"] == "2"
    # The spec fixes paging, not insertion order: the collection is served in
    # the server's stable order (ORDER BY created_at, id — RC-1), so the two
    # pages must partition the filtered set exactly once and a repeated page
    # request must return the same entry.
    assert second.body[0]["code"] != page.body[0]["code"]
    assert sorted([page.body[0]["code"], second.body[0]["code"]]) == ["M1", "M2"]
    repeat = call("GET", f"{RD}?type=milestoneCode&limit=1&offset=0")
    assert repeat.status == 200
    assert repeat.body[0]["code"] == page.body[0]["code"]


def test_service_catalog__reference_data__fields_unknown_attribute_400() -> None:
    """An unknown fields= attribute is a 400; a valid selection projects."""
    _create_rd()
    refused = call("GET", f"{RD}?fields=bogusAttribute")
    _assert_tmf_error(refused, 400)
    assert "bogusAttribute" in refused.body["message"]

    projected = call("GET", f"{RD}?fields=name")
    assert projected.status == 200
    for item in projected.body:
        # Identity + required fields always survive the projection.
        assert {"id", "href", "@type", "type", "code", "name", "status"} <= set(item)
        assert "description" not in item


# ===========================================================================
# add-catalog-effective-dates-and-promotion (task 10.1): the promotionRequest
# and auditRecord contract surfaces. The state-dependent 409 reason set and
# the admin-only approval are pinned by the service unit suites
# (services/service-catalog/tests/test_sc_promotions*.py); these explicit tests
# pin the contract SHAPES the generated suite cannot guarantee.
# ===========================================================================

PROMOTIONS = f"{BASE}/promotionRequest"
AUDIT_RECORDS = f"{BASE}/auditRecord"


def _promotion_create_body(source_id: str, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "sourceType": "specification",
        "sourceVersionId": source_id,
        "targetEnvironment": "test",
        "reason": "contract promotion",
    }
    body.update(overrides)
    return body


def test_service_catalog__promotion_create__closed_payload_unknown_key_400() -> None:
    """The create payload is closed: a key outside
    {sourceType, sourceVersionId, targetEnvironment, reason} — including
    server-owned ``state``/``requesterId``/``approverId`` — is a 400."""
    for forbidden in ("state", "requesterId", "approverId", "id", "environment"):
        reset_harness()
        refused = call(
            "POST",
            PROMOTIONS,
            headers={"Idempotency-Key": f"sc-closed-{forbidden}"},
            json_body=_promotion_create_body(str(SPEC_CFS_ACTIVE_ID), **{forbidden: "x"}),
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"


def test_service_catalog__promotion_create__missing_idempotency_key_400() -> None:
    """Promotion create requires an Idempotency-Key (400 MissingIdempotencyKey)."""
    refused = call(
        "POST",
        PROMOTIONS,
        json_body=_promotion_create_body(str(SPEC_CFS_ACTIVE_ID)),
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "MissingIdempotencyKey"


def test_service_catalog__promotion_create__unknown_source_404() -> None:
    """An unknown source version is a TMF 404 (the create path's referential
    guard). A successful create + idempotent replay is pinned by the unit suite
    (test_sc_promotions.py) — the contract harness does not wire the promotion
    SQL path (see the paging test's note)."""
    refused = call(
        "POST",
        PROMOTIONS,
        headers={"Idempotency-Key": "sc-promo-unknown-1"},
        json_body=_promotion_create_body("ss-does-not-exist"),
    )
    _assert_tmf_error(refused, 404)


def test_service_catalog__promotion_list__paging_headers_and_filters() -> None:
    """The promotion collection pages with the TMF headers and filters on
    state/targetEnvironment/sourceType.

    NOTE: the service-catalog contract harness wires the spec/rule/pattern
    routes to the in-memory ``MemStore`` but not the promotion SQL path
    (``load_spec_summary`` + the promotion write path), so a successful
    promotion create is not reachable here; the Schemathesis conformance test
    exercises the route's response shapes and the create/replay/list/409
    behaviour is pinned by the unit suite (test_sc_promotions.py). This test
    therefore pins the empty-collection paging shape only."""
    page = call("GET", f"{PROMOTIONS}?state=pendingApproval&limit=10&offset=0")
    assert page.status == 200
    assert page.headers["x-total-count"] == "0"
    assert page.headers["x-result-count"] == "0"
    assert page.body == []
    empty = call("GET", f"{PROMOTIONS}?state=rejected")
    assert empty.status == 200
    assert empty.headers["x-total-count"] == "0"
    assert empty.body == []


def test_service_catalog__audit_record__write_methods_refused_405() -> None:
    """Every write method on the audit paths is a TMF-shaped 405."""
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        refused = call(method, AUDIT_RECORDS, json_body={"action": "created"})
        _assert_tmf_error(refused, 405)
        assert refused.body["reason"] == "MethodNotAllowed"
        item = call(method, f"{AUDIT_RECORDS}/00000000-0000-4000-8000-000000000001")
        _assert_tmf_error(item, 405)
        assert item.body["reason"] == "MethodNotAllowed"


def test_service_catalog__promotion_and_audit__unauthenticated_401() -> None:
    """Every new route answers a missing bearer token with the TMF 401."""
    for path in (PROMOTIONS, AUDIT_RECORDS, f"{PROMOTIONS}/x"):
        refused = call("GET", path, headers={"Authorization": ""})
        _assert_tmf_error(refused, 401)


def test_service_catalog__audit_record__empty_collection_paging_shape() -> None:
    """The audit collection pages with the TMF headers even when empty.

    NOTE: the service-catalog contract harness wires the spec/rule/pattern
    routes to the in-memory ``MemStore`` but not the audit write, so a committed
    change does not produce an audit record here; the audit filters/paging/
    fields behaviour is pinned by the unit suite (test_audit_records.py) and by
    the product-catalog contract test (which wires the audit write)."""
    page = call("GET", f"{AUDIT_RECORDS}?offset=0&limit=10")
    assert page.status == 200
    assert page.headers["x-total-count"] == "0"
    assert page.headers["x-result-count"] == "0"
    assert page.body == []
    unknown = call("GET", f"{AUDIT_RECORDS}/00000000-0000-4000-8000-000000000001")
    _assert_tmf_error(unknown, 404)


# ---------------------------------------------------------------------------
# Task 10.1 gaps (design › Test design hooks › Contract tests): the closed
# PATCH allowlist refuses ``environment`` and a contradictory effective window
# is a 400. (The skip-environment promotion 400 is unreachable in this harness —
# it needs the promotion SQL path to load a valid source — and is pinned by the
# unit suite test_sc_promotions.py::test_create_skip_environment_returns_400.)
# ---------------------------------------------------------------------------


def test_service_catalog__patch_environment__immutable_400() -> None:
    """Scenario: Environments scope service catalog configuration — ``environment``
    is immutable after creation. The merge-patch allow-list
    {name, description, validFrom, validTo, characteristics, lifecycleStatus}
    excludes it, so a PATCH naming it is a 400 naming the key in every state."""
    for spec_id in (SPEC_DRAFT_ID, SPEC_CFS_ACTIVE_ID):
        reset_harness()
        refused = call(
            "PATCH",
            _spec(str(spec_id)),
            json_body={"environment": "test"},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
        assert "environment" in refused.body["message"], "the 400 names the key"
        stored = call("GET", _spec(str(spec_id))).body
        assert stored["environment"] == "dev"


def test_service_catalog__effective_window__contradictory_400() -> None:
    """Scenario: A contradictory effective window is rejected — ``validTo`` at or
    before ``validFrom`` is a 400 InvalidInput storing nothing.

    NOTE: only the creation leg is pinned here. The contract harness patches the
    repository work-functions to the in-memory ``MemStore``, which does not
    persist effective dates across a merge-patch, so the PATCH leg (validTo set
    against the stored validFrom) is not faithfully observable at this level —
    it is pinned at the unit level instead, against the real ``specs.py`` over
    ``sc_fakedb``: ``test_sc_effective_dates_hardening.py`` (S2b, patch leg)."""
    before = _collection_count(SPECS)
    refused = call(
        "POST",
        SPECS,
        headers={"Idempotency-Key": "sc-window-create-bad"},
        json_body={
            "name": "Contradictory Window",
            "serviceRole": "CFS",
            "validFrom": "2027-03-01T00:00:00Z",
            "validTo": "2027-02-01T00:00:00Z",
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "validTo" in refused.body["message"], "the 400 names the window violation"
    assert _collection_count(SPECS) == before, "a rejected creation stores nothing"


# ===========================================================================
# add-archetype-registry (task 8.1): the service-catalog archetype, modifier
# and archetypeResolution contract surfaces plus the pattern-retirement guard.
# The generated Schemathesis suite proves every new operation's shapes; these
# explicit cases pin the deterministic semantics (every error status, the
# nine registry routes, idempotency, paging/fields/filters, resolution,
# retirement/guards, fail-closed 503s and the event/outbox/audit legs).
# ===========================================================================

ARCHETYPES = f"{BASE}/archetype"
MODIFIERS = f"{BASE}/modifier"
RESOLUTION = f"{BASE}/archetypeResolution"

_IDS = registry_ids()

_ALL_MODIFIERS = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)


def _archetype_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "code": "ship-and-bill",
        "name": "Ship & Bill",
        "pattern": {"id": str(PATTERN_DELIVERY_ID)},
        "ponrMilestone": "Delivery confirmed",
        "applicableModifiers": ["billingModel"],
    }
    body.update(overrides)
    return body


def _create_archetype(key: str = "ar-key-1", **overrides: object):
    return call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": key},
        json_body=_archetype_body(**overrides),
    )


def _modifier_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "code": "warrantyCoverage",
        "name": "Warranty coverage",
        "effect": "Adds warranty coverage",
        "valueType": "enumerated",
        "allowedValues": ["none", "standard", "extended"],
    }
    for key, value in overrides.items():
        if value is None:
            body.pop(key, None)
        else:
            body[key] = value
    return body


def _create_modifier(key: str = "md-key-1", **overrides: object):
    return call(
        "POST",
        MODIFIERS,
        headers={"Idempotency-Key": key},
        json_body=_modifier_body(**overrides),
    )


def _patch(path: str, body: dict[str, object], **headers: str):
    return call(
        "PATCH",
        path,
        headers=headers or None,
        json_body=body,
        content_type="application/merge-patch+json",
    )


def _archetype_id(code: str) -> str:
    return _IDS[f"archetype_{code.replace('-', '_')}"]


def _modifier_id(code: str) -> str:
    # The seed ids use snake_case keys (siteBound -> modifier_site_bound).
    snake = "".join("_" + ch.lower() if ch.isupper() else ch for ch in code)
    return _IDS[f"modifier_{snake}"]


def _full_managed_declarations(**overrides: str) -> tuple[ModifierDeclarationView, ...]:
    values = {
        "siteBound": "yes",
        "equipmentOwnership": "rental",
        "delivery": "onNet",
        "buildRequired": "no",
        "billingModel": "flatRecurring",
        "install": "self",
        "highAvailability": "no",
    }
    values.update(overrides)
    declarations = [
        ModifierDeclarationView(modifier=code, value=value)
        for code, value in values.items()
    ]
    declarations.append(
        ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=50)
    )
    return tuple(declarations)


def _product_view(
    version_id: str,
    *,
    archetype: str | None,
    declarations: tuple[ModifierDeclarationView, ...] = (),
    lifecycle_status: str = "active",
) -> ProductSpecView:
    return ProductSpecView(
        id=version_id,
        lifecycle_status=lifecycle_status,
        archetype=archetype,
        modifiers=declarations,
    )


# ---------------------------------------------------------------------------
# Seed catalogue + collection surfaces
# ---------------------------------------------------------------------------


def test_service_catalog__registry_seed__six_archetypes_and_eight_modifiers_listed() -> (
    None
):
    """Scenarios: The six archetypes are listed; Managed Hardware + Service
    applies every modifier; Managed Hardware + Service seeds a construction
    variant; the eight modifiers are listed; an enumerated modifier lists its
    allowed values; the quantity modifier is integer-typed."""
    listed = call("GET", f"{ARCHETYPES}?status=active&limit=100")
    assert listed.status == 200, listed.body
    assert listed.headers["x-total-count"] == "6"
    assert listed.headers["x-result-count"] == "6"
    archetypes = {item["code"]: item for item in listed.body}
    assert set(archetypes) == {
        "shared-connectivity",
        "dedicated-connectivity",
        "managed-hardware-service",
        "unified-communications",
        "pure-service",
        "professional-services",
    }
    assert archetypes["shared-connectivity"]["name"] == "Shared Connectivity"
    assert archetypes["dedicated-connectivity"]["name"] == "Dedicated Connectivity"
    assert (
        archetypes["managed-hardware-service"]["name"]
        == "Managed Hardware + Service"
    )
    assert archetypes["unified-communications"]["name"] == "Unified Communications"
    assert archetypes["pure-service"]["name"] == "Pure Service"
    assert archetypes["professional-services"]["name"] == "Professional Services"
    for item in listed.body:
        assert item["status"] == "active"
        assert item["pattern"]["id"], "each archetype references a pattern"
        assert item["applicableModifiers"], "non-empty applicableModifiers"
        assert item["ponrMilestone"], "non-empty default ponrMilestone"

    managed = archetypes["managed-hardware-service"]
    assert set(managed["applicableModifiers"]) == set(_ALL_MODIFIERS)
    assert managed["pattern"]["id"] == _IDS["pattern_managed_hardware_service"]
    assert managed["ponrMilestone"] == "Service activated"
    base = call("GET", f"{PATTERNS}/{managed['pattern']['id']}")
    assert base.status == 200
    assert base.body["lifecycleStatus"] == "published"
    ponr_steps = [step for step in base.body["steps"] if step.get("ponr") is True]
    assert len(ponr_steps) == 1
    assert ponr_steps[0]["name"] == "Service activated"

    variants = managed["patternVariants"]
    assert len(variants) == 1
    assert variants[0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert variants[0]["ponrMilestone"] == "Construction complete"
    variant_pattern_id = variants[0]["pattern"]["id"]
    assert variant_pattern_id != managed["pattern"]["id"]
    construction = call("GET", f"{PATTERNS}/{variant_pattern_id}")
    assert construction.status == 200
    assert construction.body["lifecycleStatus"] == "published"
    construction_ponr = [
        step for step in construction.body["steps"] if step.get("ponr") is True
    ]
    assert len(construction_ponr) == 1
    assert construction_ponr[0]["name"] == "Construction complete"

    modifiers = call("GET", f"{MODIFIERS}?status=active&limit=100")
    assert modifiers.status == 200, modifiers.body
    assert modifiers.headers["x-total-count"] == "8"
    by_code = {item["code"]: item for item in modifiers.body}
    assert set(by_code) == set(_ALL_MODIFIERS)
    for item in modifiers.body:
        assert item["status"] == "active"
        assert item["name"]
        assert item["effect"]
    assert by_code["delivery"]["valueType"] == "enumerated"
    assert by_code["delivery"]["allowedValues"] == [
        "onNet",
        "offNet",
        "partner",
        "external",
    ]
    assert by_code["quantitySeat"]["valueType"] == "integer"
    assert by_code["quantitySeat"]["minimum"] == 1
    assert by_code["quantitySeat"]["maximum"] == 10000
    assert "allowedValues" not in by_code["quantitySeat"]


def test_service_catalog__archetype__collection_filterable_by_status_and_paged() -> (
    None
):
    """Scenario: Collection is filterable by status and paged."""
    created = _create_archetype(key="ar-list")
    assert created.status == 201, created.body
    retired = _patch(
        f"{ARCHETYPES}/{created.body['id']}", {"status": "retired"}
    )
    assert retired.status == 200

    page = call("GET", f"{ARCHETYPES}?status=retired&offset=0&limit=2")
    assert page.status == 200
    assert all(item["status"] == "retired" for item in page.body)
    assert len(page.body) == 1
    assert page.headers["x-total-count"] == "1"
    assert page.headers["x-result-count"] == "1"

    unfiltered_page = call("GET", f"{ARCHETYPES}?offset=0&limit=2")
    assert unfiltered_page.status == 200
    assert len(unfiltered_page.body) <= 2
    assert unfiltered_page.headers["x-total-count"] == "7"
    assert unfiltered_page.headers["x-result-count"] == "2"

    active = call("GET", f"{ARCHETYPES}?status=active")
    assert active.headers["x-total-count"] == "6"


def test_service_catalog__archetype__list_fields_projection_and_invalid_inputs() -> (
    None
):
    """TMF630 fields= projection; invalid status/offset/limit/fields are 400
    naming the offending parameter (review-focus item 1)."""
    projected = call("GET", f"{ARCHETYPES}?fields=name&limit=2")
    assert projected.status == 200
    for item in projected.body:
        assert {"id", "href", "@type", "code", "name", "status"} <= set(item)
        assert "description" not in item
        assert "patternVariants" not in item

    for query, parameter in (
        ("status=bogus", "status"),
        ("offset=-1", "offset"),
        ("offset=abc", "offset"),
        ("limit=0", "limit"),
        ("limit=1001", "limit"),
        ("fields=bogusAttribute", "bogusAttribute"),
        ("code=", "code"),
    ):
        refused = call("GET", f"{ARCHETYPES}?{query}")
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
        assert parameter.lower() in refused.body["message"].lower(), (
            f"{query} did not name {parameter}: {refused.body}"
        )


def test_service_catalog__modifier__list_fields_projection_and_invalid_inputs() -> (
    None
):
    """TMF630 fields= projection and invalid filters on /modifier."""
    projected = call("GET", f"{MODIFIERS}?fields=name&limit=2")
    assert projected.status == 200
    for item in projected.body:
        assert {"id", "href", "@type", "code", "name", "effect", "valueType", "status"} <= set(item)
        assert "description" not in item
        assert "createdAt" not in item
    one = call("GET", f"{MODIFIERS}/{_modifier_id('delivery')}?fields=code")
    assert one.status == 200
    assert one.body["code"] == "delivery"
    assert "createdAt" not in one.body, "optional attributes are projected out"
    # The enumerated domain field is required by the Modifier schema, so the
    # projection keeps it (it can never produce a schema-violating body).

    for query, parameter in (
        ("status=bogus", "status"),
        ("offset=-1", "offset"),
        ("limit=0", "limit"),
        ("fields=bogusAttribute", "bogusAttribute"),
    ):
        refused = call("GET", f"{MODIFIERS}?{query}")
        _assert_tmf_error(refused, 400)
        assert parameter.lower() in refused.body["message"].lower()


# ---------------------------------------------------------------------------
# Requirement: Archetype registry resources follow TMF630 conventions
# ---------------------------------------------------------------------------


def test_service_catalog__archetype__create_and_retrieve_201_location_reads_back() -> (
    None
):
    """Scenario: Create and retrieve an archetype (+ event, outbox, audit legs)."""
    created = call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "ar-create-1", "X-Correlation-Id": "corr-1"},
        json_body=_archetype_body(),
    )
    assert created.status == 201, created.body
    assert created.headers.get("location"), "201 must carry a Location header"
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "Archetype"
    assert body["code"] == "ship-and-bill"
    assert body["name"] == "Ship & Bill"
    assert body["status"] == "active"
    assert body["pattern"]["id"] == str(PATTERN_DELIVERY_ID)
    assert body["ponrMilestone"] == "Delivery confirmed"
    assert body["applicableModifiers"] == ["billingModel"]

    read = call("GET", f"{ARCHETYPES}/{body['id']}")
    assert read.status == 200
    assert read.body["id"] == body["id"]
    assert read.body["code"] == "ship-and-bill"

    # Exactly one ArchetypeStateChangeEvent in the CloudEvents envelope.
    envelopes = published_envelopes()
    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert envelope["specversion"] == "1.0"
    assert envelope["source"] == "urn:galaxy:service-catalog"
    assert envelope["type"] == "galaxy.service-catalog.ArchetypeStateChangeEvent"
    assert envelope["subject"] == body["id"]
    assert envelope["correlationid"] == "corr-1"
    assert "orderid" not in envelope
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["eventType"] == "ArchetypeStateChangeEvent"
    payload = envelope["data"]["event"]["archetype"]
    assert set(payload) <= {"id", "code", "name", "status"}
    assert payload["id"] == body["id"]
    assert payload["code"] == "ship-and-bill"
    assert payload["status"] == "active"

    # The transactional outbox row shares the envelope id.
    outbox = reference_dsql().outbox
    assert len(outbox) == 1
    assert outbox[0]["id"] == envelope["id"]

    # One immutable audit record for the create.
    rows = audit_rows()
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "archetype"
    assert rows[0]["entity_id"] == body["id"]
    assert rows[0]["action"] == "created"
    assert rows[0]["environment"] == "dev"
    assert rows[0]["correlation_id"] == "corr-1"
    assert rows[0]["new_values"]["code"] == "ship-and-bill"


def test_service_catalog__archetype__unknown_id_returns_tmf_404() -> None:
    """Scenario: Unknown archetype id returns a TMF 404."""
    for bad_id in ("ar-does-not-exist", str(uuid.uuid4())):
        refused = call("GET", f"{ARCHETYPES}/{bad_id}")
        _assert_tmf_error(refused, 404)
    _assert_tmf_error(
        _patch(f"{ARCHETYPES}/ar-does-not-exist", {"description": "x"}), 404
    )


def test_service_catalog__archetype__invalid_payload_missing_code_named() -> None:
    """Scenario: An invalid archetype payload is rejected (naming code)."""
    before = _collection_count(ARCHETYPES)
    refused = _create_archetype(key="ar-no-code", code=None)
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "code" in refused.body["message"]
    assert _collection_count(ARCHETYPES) == before


def test_service_catalog__archetype__missing_applicable_modifiers_rejected() -> None:
    """Scenario: A missing applicable modifier list is rejected."""
    before = _collection_count(ARCHETYPES)
    refused = _create_archetype(key="ar-no-modifiers", applicableModifiers=None)
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "applicableModifiers" in refused.body["message"]
    assert _collection_count(ARCHETYPES) == before


def test_service_catalog__archetype__merge_patch_edits_description_without_event() -> (
    None
):
    """Scenario: Merge-patch edits the description (no event, audit prior/new)."""
    pure_id = _archetype_id("pure-service")
    before = call("GET", f"{ARCHETYPES}/{pure_id}").body
    patched = _patch(
        f"{ARCHETYPES}/{pure_id}",
        {"description": "A pure service archetype."},
        **{"X-Correlation-Id": "corr-7"},
    )
    assert patched.status == 200, patched.body
    assert patched.body["description"] == "A pure service archetype."
    for key in ("id", "code", "name", "status", "pattern", "ponrMilestone", "applicableModifiers"):
        assert patched.body[key] == before[key], f"{key} must be unchanged"
    assert published_envelopes() == [], "a content edit publishes nothing"
    assert reference_dsql().outbox == []
    rows = audit_rows()
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "archetype"
    assert rows[0]["action"] == "updated"
    assert rows[0]["correlation_id"] == "corr-7"
    assert rows[0]["old_values"]["description"] is None or rows[0]["old_values"].get("description") != "A pure service archetype."
    assert rows[0]["new_values"]["description"] == "A pure service archetype."


# ---------------------------------------------------------------------------
# Requirement: Archetype definition shape and immutable identity
# ---------------------------------------------------------------------------


def test_service_catalog__archetype__duplicate_code_is_409_naming_existing() -> None:
    """Scenario: A duplicate code is a conflict."""
    before = _collection_count(ARCHETYPES)
    refused = _create_archetype(key="ar-dup", code="pure-service")
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert "pure-service" in refused.body["message"]
    assert _collection_count(ARCHETYPES) == before


def test_service_catalog__archetype__patching_code_is_refused() -> None:
    """Scenario: Patching the code is refused."""
    refused = _patch(f"{ARCHETYPES}/{_archetype_id('pure-service')}", {"code": "pure"})
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    stored = call("GET", f"{ARCHETYPES}/{_archetype_id('pure-service')}").body
    assert stored["code"] == "pure-service"


# ---------------------------------------------------------------------------
# Requirement: Archetype applicable modifiers are active modifier definitions
# ---------------------------------------------------------------------------


def test_service_catalog__archetype__unknown_applicable_modifier_rejected() -> None:
    """Scenario: An unknown applicable modifier code is rejected."""
    before = _collection_count(ARCHETYPES)
    refused = _create_archetype(
        key="ar-unknown-modifier", applicableModifiers=["billingModel", "magic"]
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "magic" in refused.body["message"]
    assert _collection_count(ARCHETYPES) == before


def test_service_catalog__archetype__retired_applicable_modifier_rejected() -> None:
    """Scenario: A retired applicable modifier code is rejected (patch adding it)."""
    # Create and retire an unreferenced modifier.
    created = _create_modifier(key="md-surge", code="surgeProtection", name="Surge protection")
    assert created.status == 201, created.body
    retired = _patch(
        f"{MODIFIERS}/{created.body['id']}", {"status": "retired"}
    )
    assert retired.status == 200, retired.body

    pure_id = _archetype_id("pure-service")
    before = call("GET", f"{ARCHETYPES}/{pure_id}").body
    refused = _patch(
        f"{ARCHETYPES}/{pure_id}",
        {"applicableModifiers": ["billingModel", "quantitySeat", "highAvailability", "surgeProtection"]},
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "surgeProtection" in refused.body["message"]
    assert "retired" in refused.body["message"]
    after = call("GET", f"{ARCHETYPES}/{pure_id}").body
    assert after["applicableModifiers"] == before["applicableModifiers"]


# ---------------------------------------------------------------------------
# Requirement: Modifier definition resources follow TMF630 conventions
# ---------------------------------------------------------------------------


def test_service_catalog__modifier__create_and_retrieve_enumerated_201_reads_back() -> (
    None
):
    """Scenario: Create and retrieve a modifier definition (+ event/audit legs)."""
    created = call(
        "POST",
        MODIFIERS,
        headers={"Idempotency-Key": "md-create-enum", "X-Correlation-Id": "corr-3"},
        json_body=_modifier_body(),
    )
    assert created.status == 201, created.body
    assert created.headers.get("location"), "201 must carry a Location header"
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "Modifier"
    assert body["code"] == "warrantyCoverage"
    assert body["status"] == "active"
    assert body["valueType"] == "enumerated"
    assert body["allowedValues"] == ["none", "standard", "extended"]
    read = call("GET", f"{MODIFIERS}/{body['id']}")
    assert read.status == 200
    assert read.body["id"] == body["id"]
    assert read.body["allowedValues"] == ["none", "standard", "extended"]

    envelopes = published_envelopes()
    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert envelope["type"] == "galaxy.service-catalog.ModifierStateChangeEvent"
    assert envelope["subject"] == body["id"]
    assert envelope["correlationid"] == "corr-3"
    assert "orderid" not in envelope
    assert envelope["data"]["eventId"] == envelope["id"]
    payload = envelope["data"]["event"]["modifier"]
    assert set(payload) <= {"id", "code", "name", "status"}
    assert payload["code"] == "warrantyCoverage"
    assert payload["status"] == "active"
    assert len(reference_dsql().outbox) == 1
    rows = audit_rows()
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "modifier"
    assert rows[0]["action"] == "created"
    assert rows[0]["correlation_id"] == "corr-3"


def test_service_catalog__modifier__create_integer_stored_and_readable() -> None:
    """Scenario: An integer modifier is stored and readable."""
    created = _create_modifier(
        key="md-create-int",
        code="seatCount",
        name="Seat count",
        valueType="integer",
        allowedValues=None,
        minimum=1,
        maximum=500,
    )
    assert created.status == 201, created.body
    body = created.body
    assert body["valueType"] == "integer"
    assert body["minimum"] == 1
    assert body["maximum"] == 500
    assert "allowedValues" not in body
    read = call("GET", f"{MODIFIERS}/{body['id']}").body
    assert read["valueType"] == "integer"
    assert read["minimum"] == 1
    assert read["maximum"] == 500


def test_service_catalog__modifier__unknown_id_returns_tmf_404() -> None:
    """Scenario: Unknown modifier id returns a TMF 404."""
    for bad_id in ("md-does-not-exist", str(uuid.uuid4())):
        _assert_tmf_error(call("GET", f"{MODIFIERS}/{bad_id}"), 404)
    _assert_tmf_error(
        _patch(f"{MODIFIERS}/md-does-not-exist", {"name": "x"}), 404
    )


# ---------------------------------------------------------------------------
# Requirement: Modifier definition shape and immutable identity
# ---------------------------------------------------------------------------


def test_service_catalog__modifier__enumerated_and_integer_shapes_readable() -> None:
    """Scenarios: An enumerated modifier is stored and readable; an integer
    modifier is stored and readable; patching value type is refused; editing
    name and effect is allowed."""
    # Integer shape of the seeded definition.
    quantity = call("GET", f"{MODIFIERS}/{_modifier_id('quantitySeat')}")
    assert quantity.status == 200
    assert quantity.body["valueType"] == "integer"
    assert quantity.body["minimum"] == 1
    assert quantity.body["maximum"] == 10000

    install_id = _modifier_id("install")
    before = call("GET", f"{MODIFIERS}/{install_id}").body
    assert before["valueType"] == "enumerated"
    refused = _patch(f"{MODIFIERS}/{install_id}", {"valueType": "integer"})
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "valueType" in refused.body["message"]
    assert call("GET", f"{MODIFIERS}/{install_id}").body["valueType"] == "enumerated"

    edited = _patch(
        f"{MODIFIERS}/{install_id}",
        {"name": "Installation", "effect": "Selects who installs the equipment."},
    )
    assert edited.status == 200, edited.body
    assert edited.body["name"] == "Installation"
    assert edited.body["effect"] == "Selects who installs the equipment."
    assert edited.body["code"] == "install"
    assert edited.body["valueType"] == "enumerated"
    assert published_envelopes() == [], "a content edit publishes no event"


def test_service_catalog__modifier__duplicate_code_is_409_naming_existing() -> None:
    """Scenario: A duplicate modifier code is a conflict."""
    before = _collection_count(MODIFIERS)
    refused = _create_modifier(key="md-dup", code="install")
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert "install" in refused.body["message"]
    assert _collection_count(MODIFIERS) == before


# ---------------------------------------------------------------------------
# Requirement: Modifier value domains are validated
# ---------------------------------------------------------------------------


def test_service_catalog__modifier__invalid_domains_are_400_naming_allowed_values() -> (
    None
):
    """Scenarios: An empty or duplicate allowed-value list is rejected."""
    before = _collection_count(MODIFIERS)
    for allowed in ([], ["self", "self"]):
        refused = _create_modifier(
            key=f"md-bad-values-{len(allowed)}",
            code="badValues",
            allowedValues=allowed,
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
        assert "allowedValues" in refused.body["message"]
    assert _collection_count(MODIFIERS) == before


def test_service_catalog__modifier__integer_domain_minimum_above_maximum_400() -> None:
    """Scenario: An integer domain with minimum above maximum is rejected."""
    before = _collection_count(MODIFIERS)
    refused = _create_modifier(
        key="md-bad-bounds",
        code="badBounds",
        valueType="integer",
        allowedValues=None,
        minimum=10,
        maximum=5,
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "minimum" in refused.body["message"]
    assert "maximum" in refused.body["message"]
    assert _collection_count(MODIFIERS) == before


# ---------------------------------------------------------------------------
# Requirement: Archetype and modifier definitions are retired, never deleted
# ---------------------------------------------------------------------------


def test_service_catalog__modifier__retirement_succeeds_readable_and_no_reactivation() -> (
    None
):
    """Scenarios: Retirement succeeds and the definition stays readable;
    Reactivating a retired definition is refused."""
    created = _create_modifier(
        key="md-retire-create", code="surgeProtection", name="Surge protection"
    )
    assert created.status == 201, created.body
    modifier_id = created.body["id"]
    retired = _patch(f"{MODIFIERS}/{modifier_id}", {"status": "retired"})
    assert retired.status == 200, retired.body
    assert retired.body["status"] == "retired"

    envelopes = published_envelopes()
    assert len(envelopes) == 2, "one event on create and one on retirement"
    retirement_event = envelopes[-1]
    assert (
        retirement_event["type"]
        == "galaxy.service-catalog.ModifierStateChangeEvent"
    )
    assert retirement_event["subject"] == modifier_id
    assert retirement_event["data"]["event"]["modifier"]["code"] == "surgeProtection"
    assert retirement_event["data"]["event"]["modifier"]["status"] == "retired"

    read = call("GET", f"{MODIFIERS}/{modifier_id}")
    assert read.status == 200
    assert read.body["status"] == "retired"
    unfiltered = call("GET", f"{MODIFIERS}?limit=100")
    assert any(item["id"] == modifier_id for item in unfiltered.body), (
        "the unfiltered collection still returns the retired definition"
    )
    active_only = call("GET", f"{MODIFIERS}?status=active&limit=100")
    assert all(item["id"] != modifier_id for item in active_only.body)

    refused = _patch(f"{MODIFIERS}/{modifier_id}", {"status": "active"})
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert call("GET", f"{MODIFIERS}/{modifier_id}").body["status"] == "retired"
    assert len(published_envelopes()) == 2, "no event on a refused reactivation"

    # Same-status re-application is a 200 no-op with no event.
    noop = _patch(f"{MODIFIERS}/{modifier_id}", {"status": "retired"})
    assert noop.status == 200
    assert len(published_envelopes()) == 2


def test_service_catalog__archetype__retirement_stays_readable_and_reactivation_409() -> (
    None
):
    """Scenarios: retirement of an archetype stays readable; reactivating a
    retired archetype is refused; a retired archetype's pattern is protected."""
    created = _create_archetype(key="ar-retire")
    assert created.status == 201, created.body
    archetype_id = created.body["id"]
    retired = _patch(
        f"{ARCHETYPES}/{archetype_id}",
        {"status": "retired"},
        **{"X-Correlation-Id": "corr-2"},
    )
    assert retired.status == 200, retired.body
    assert retired.body["status"] == "retired"

    envelopes = published_envelopes()
    assert len(envelopes) == 2
    retirement_event = envelopes[-1]
    assert (
        retirement_event["type"]
        == "galaxy.service-catalog.ArchetypeStateChangeEvent"
    )
    assert retirement_event["subject"] == archetype_id
    assert retirement_event["correlationid"] == "corr-2"
    assert retirement_event["data"]["event"]["archetype"]["status"] == "retired"
    assert len(reference_dsql().outbox) == 2

    read = call("GET", f"{ARCHETYPES}/{archetype_id}")
    assert read.status == 200
    assert read.body["status"] == "retired"
    unfiltered = call("GET", f"{ARCHETYPES}?limit=100")
    assert any(item["id"] == archetype_id for item in unfiltered.body)

    refused = _patch(f"{ARCHETYPES}/{archetype_id}", {"status": "active"})
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert call("GET", f"{ARCHETYPES}/{archetype_id}").body["status"] == "retired"
    assert len(published_envelopes()) == 2

    # The retired archetype's base pattern is still protected (any status).
    pattern_retire = _patch(
        f"{PATTERNS}/{PATTERN_DELIVERY_ID}", {"lifecycleStatus": "retired"}
    )
    _assert_tmf_error(pattern_retire, 409)
    assert "ship-and-bill" in pattern_retire.body["message"]
    pattern_after = call("GET", f"{PATTERNS}/{PATTERN_DELIVERY_ID}").body
    assert pattern_after["lifecycleStatus"] == "published"
    assert all(
        envelope["type"]
        != "galaxy.service-catalog.FulfillmentPatternStateChangeEvent"
        for envelope in published_envelopes()
    )


def test_service_catalog__archetype__retiring_referenced_by_active_spec_409() -> None:
    """Scenario: Retiring an archetype referenced by an active product
    specification is refused (naming the specification version)."""
    version_id = str(uuid.uuid4())
    set_product(
        _product_view(
            version_id,
            archetype="pure-service",
            declarations=(
                ModifierDeclarationView(modifier="billingModel", value="usage"),
                ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=10),
                ModifierDeclarationView(modifier="highAvailability", value="no"),
            ),
        )
    )
    pure_id = _archetype_id("pure-service")
    refused = _patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_tmf_error(refused, 409)
    assert "pure-service" in refused.body["message"] or refused.body["reason"] == "StateConflict"
    assert version_id in refused.body["message"], "the 409 names the specification version"
    assert call("GET", f"{ARCHETYPES}/{pure_id}").body["status"] == "active"
    assert published_envelopes() == [], "no ArchetypeStateChangeEvent on a refused retirement"
    assert reference_dsql().outbox == []
    assert audit_rows() == []
    # The guard read asked the peer for this archetype's active declarations.
    assert catalog_list_calls()[-1]["archetype"] == "pure-service"


def test_service_catalog__registry_guards__active_spec_in_another_environment_blocks_retirement() -> (
    None
):
    """Scenario: An active specification in another environment blocks retirement."""
    prod_version_id = "6b1c2d3e-0000-4000-8000-00000000a001"
    set_product(
        _product_view(
            prod_version_id,
            archetype="pure-service",
            declarations=(
                ModifierDeclarationView(modifier="billingModel", value="usage"),
                ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=10),
                ModifierDeclarationView(modifier="highAvailability", value="no"),
            ),
        )
    )
    pure_id = _archetype_id("pure-service")
    refused = _patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_tmf_error(refused, 409)
    assert prod_version_id in refused.body["message"]
    assert call("GET", f"{ARCHETYPES}/{pure_id}").body["status"] == "active"
    assert published_envelopes() == []


# ---------------------------------------------------------------------------
# Requirement: Registry edits that would invalidate active product specifications are refused
# ---------------------------------------------------------------------------


def test_service_catalog__registry_guards__edit_removing_applicable_modifier_used_by_spec_409() -> (
    None
):
    """Scenario: Removing an applicable modifier used by an active specification
    is refused (naming the specification version)."""
    version_id = str(uuid.uuid4())
    set_product(
        _product_view(
            version_id,
            archetype="managed-hardware-service",
            declarations=_full_managed_declarations(),
        )
    )
    managed_id = _archetype_id("managed-hardware-service")
    before = call("GET", f"{ARCHETYPES}/{managed_id}").body
    remaining = [code for code in _ALL_MODIFIERS if code != "billingModel"]
    refused = _patch(
        f"{ARCHETYPES}/{managed_id}", {"applicableModifiers": list(remaining)}
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert version_id in refused.body["message"]
    assert "billingModel" in refused.body["message"]
    after = call("GET", f"{ARCHETYPES}/{managed_id}").body
    assert after["applicableModifiers"] == before["applicableModifiers"]
    assert published_envelopes() == []
    assert audit_rows() == []


def test_service_catalog__registry_guards__edit_removing_allowed_value_used_by_spec_409() -> (
    None
):
    """Scenario: Removing an allowed value used by an active specification is refused."""
    version_id = str(uuid.uuid4())
    set_product(
        _product_view(
            version_id,
            archetype="managed-hardware-service",
            declarations=_full_managed_declarations(install="pro"),
        )
    )
    install_id = _modifier_id("install")
    before = call("GET", f"{MODIFIERS}/{install_id}").body
    refused = _patch(
        f"{MODIFIERS}/{install_id}", {"allowedValues": ["self", "takeover", "none"]}
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert version_id in refused.body["message"]
    assert "install" in refused.body["message"]
    assert "pro" in refused.body["message"]
    after = call("GET", f"{MODIFIERS}/{install_id}").body
    assert after["allowedValues"] == before["allowedValues"]
    assert published_envelopes() == []
    assert audit_rows() == []


def test_service_catalog__registry_guards__edit_keeping_declarations_valid_succeeds() -> (
    None
):
    """Scenario: An edit that keeps declarations valid succeeds (unused value
    removed; 200 and the new allowed values)."""
    for value in ("self", "pro"):
        set_product(
            _product_view(
                str(uuid.uuid4()),
                archetype="managed-hardware-service",
                declarations=_full_managed_declarations(install=value),
            )
        )
    install_id = _modifier_id("install")
    edited = _patch(
        f"{MODIFIERS}/{install_id}",
        {"allowedValues": ["self", "pro", "takeover"]},
    )
    assert edited.status == 200, edited.body
    assert edited.body["allowedValues"] == ["self", "pro", "takeover"]
    assert published_envelopes() == [], "a domain edit publishes no event"
    assert call("GET", f"{MODIFIERS}/{install_id}").body["allowedValues"] == [
        "self",
        "pro",
        "takeover",
    ]


def test_service_catalog__modifier__f3_removing_value_used_by_archetype_condition_409() -> (
    None
):
    """F-3: removing a value referenced by an active archetype variant condition
    is a 409 naming the archetype; the domain is unchanged."""
    build_id = _modifier_id("buildRequired")
    before = call("GET", f"{MODIFIERS}/{build_id}").body
    refused = _patch(f"{MODIFIERS}/{build_id}", {"allowedValues": ["no"]})
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert "buildRequired" in refused.body["message"]
    assert "managed-hardware-service" in refused.body["message"]
    after = call("GET", f"{MODIFIERS}/{build_id}").body
    assert after["allowedValues"] == before["allowedValues"]
    assert published_envelopes() == []
    assert audit_rows() == []


# ---------------------------------------------------------------------------
# Requirement: Registry reference guards span all environments and fail closed
# ---------------------------------------------------------------------------


def test_service_catalog__registry_guards__retirement_fails_closed_catalog_unavailable() -> (
    None
):
    """Scenario: Retirement fails closed when the product catalog is unavailable."""
    set_catalog_list_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="product-catalog is unavailable (timed out)",
        )
    )
    pure_id = _archetype_id("pure-service")
    refused = _patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in refused.body["message"]
    assert call("GET", f"{ARCHETYPES}/{pure_id}").body["status"] == "active"
    assert published_envelopes() == []
    assert reference_dsql().outbox == []
    assert audit_rows() == []


def test_service_catalog__registry_guards__invalidating_edit_fails_closed_catalog_unavailable() -> (
    None
):
    """Scenario: An invalidating edit fails closed when the product catalog is
    unavailable (503 naming product-catalog; unchanged; no audit record)."""
    set_catalog_list_error(TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="UpstreamUnavailable", message="product-catalog is unavailable"))
    install_id = _modifier_id("install")
    before = call("GET", f"{MODIFIERS}/{install_id}").body
    refused = _patch(
        f"{MODIFIERS}/{install_id}", {"allowedValues": ["self", "pro", "takeover"]}
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in refused.body["message"]
    after = call("GET", f"{MODIFIERS}/{install_id}").body
    assert after["allowedValues"] == before["allowedValues"]
    assert audit_rows() == [], "no audit record on a fail-closed edit"
    assert published_envelopes() == []
    assert reference_dsql().outbox == []


def test_service_catalog__resolution__fails_closed_catalog_unavailable() -> None:
    """Scenario: Resolution fails closed when the product catalog is unavailable."""
    set_product_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="product-catalog is unavailable (timed out)",
        )
    )
    refused = call(
        "GET", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in refused.body["message"]
    assert published_envelopes() == []
    assert reference_dsql().outbox == []


def test_service_catalog__resolution__forwards_bearer_and_fails_closed_real_client() -> (
    None
):
    """Resolution through the real ``ProductCatalogClient`` fails closed (503)
    when the upstream is unreachable, and the bearer token never leaks."""
    from service_catalog.product_catalog_client import ProductCatalogClient

    class _Unreachable:
        def __call__(self, host: str, port: int, timeout: float) -> Any:
            raise OSError("connection refused")

    deps_catalog = ProductCatalogClient(
        "https://product-catalog.example/tmf-api/productCatalogManagement/v5",
        connection_factory=_Unreachable(),
    )
    from service_catalog import deps

    deps.set_catalog(deps_catalog)
    token = "Bearer SENTINEL-RESOLUTION-TOKEN-1234567890"
    refused = call(
        "GET",
        f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}",
        headers={"Authorization": token},
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in refused.body["message"]
    assert "SENTINEL" not in str(refused.body)


# ---------------------------------------------------------------------------
# Requirement: Archetype and modifier mutations require the service-designer role
# ---------------------------------------------------------------------------


def test_service_catalog__registry_auth__unauthenticated_401_on_every_route() -> None:
    """Scenarios: An unauthenticated caller is unauthorized (401 on every route)."""
    seeded_archetype = _archetype_id("pure-service")
    seeded_modifier = _modifier_id("install")
    version_query = f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"
    targets = [
        ("GET", ARCHETYPES, None),
        ("GET", f"{ARCHETYPES}/{seeded_archetype}", None),
        ("GET", MODIFIERS, None),
        ("GET", f"{MODIFIERS}/{seeded_modifier}", None),
        ("GET", version_query, None),
        ("POST", ARCHETYPES, _archetype_body()),
        ("PATCH", f"{ARCHETYPES}/{seeded_archetype}", {"description": "x"}),
        ("POST", MODIFIERS, _modifier_body()),
        ("PATCH", f"{MODIFIERS}/{seeded_modifier}", {"name": "x"}),
    ]
    for method, path, body in targets:
        headers: dict[str, str | None] = {"Authorization": None}
        if method == "POST":
            headers["Idempotency-Key"] = "key-unauth"
        refused = call(
            method,
            path,
            headers=headers,  # type: ignore[arg-type]
            json_body=body,
            content_type="application/merge-patch+json" if method == "PATCH" else "application/json",
        )
        _assert_tmf_error(refused, 401)
    assert _collection_count(ARCHETYPES) == 6
    assert _collection_count(MODIFIERS) == 8
    assert published_envelopes() == []


def test_service_catalog__registry_authz__caller_without_role_is_403_nothing_changed() -> (
    None
):
    """Scenario: A caller without the role is forbidden (403 on mutations)."""
    set_policy(decision="EXPLICIT_DENY")
    refused = _create_archetype(key="ar-denied")
    _assert_tmf_error(refused, 403)
    assert refused.body["reason"] == "Forbidden"
    refused_modifier = _create_modifier(key="md-denied")
    _assert_tmf_error(refused_modifier, 403)
    patch_refused = _patch(f"{ARCHETYPES}/{_archetype_id('pure-service')}", {"description": "x"})
    _assert_tmf_error(patch_refused, 403)
    assert _collection_count(ARCHETYPES) == 6
    assert _collection_count(MODIFIERS) == 8
    assert audit_rows() == []
    assert published_envelopes() == []
    assert reference_dsql().outbox == []


def test_service_catalog__registry_authz__policy_unavailable_is_503_fail_closed() -> (
    None
):
    """Fail-closed Cedar: a VP outage is 503 PolicyServiceUnavailable on every
    registry mutation."""
    set_policy(raises=RuntimeError("VP timeout"))
    for result in (
        _create_archetype(key="ar-vp-down"),
        _create_modifier(key="md-vp-down"),
        _patch(f"{ARCHETYPES}/{_archetype_id('pure-service')}", {"description": "x"}),
        _patch(f"{MODIFIERS}/{_modifier_id('install')}", {"name": "x"}),
    ):
        _assert_tmf_error(result, 503)
        assert result.body["reason"] == "PolicyServiceUnavailable"
    assert _collection_count(ARCHETYPES) == 6
    assert _collection_count(MODIFIERS) == 8
    assert published_envelopes() == []
    assert audit_rows() == []


def test_service_catalog__registry_authz__any_authenticated_caller_can_read() -> None:
    """Scenario: Any authenticated caller can read (authentication-only reads)."""
    set_caller(PM_CALLER)
    assert call("GET", ARCHETYPES).status == 200
    assert call("GET", MODIFIERS).status == 200
    assert call("GET", f"{ARCHETYPES}/{_archetype_id('pure-service')}").status == 200
    assert call("GET", f"{MODIFIERS}/{_modifier_id('install')}").status == 200
    version_id = str(uuid.uuid4())
    set_product(
        _product_view(
            version_id,
            archetype="pure-service",
            declarations=(
                ModifierDeclarationView(modifier="billingModel", value="usage"),
                ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=10),
                ModifierDeclarationView(modifier="highAvailability", value="no"),
            ),
        )
    )
    resolved = call("GET", f"{RESOLUTION}?productSpecificationVersionId={version_id}")
    assert resolved.status == 200, resolved.body


def test_service_catalog__registry_authz__service_designer_authorized_201() -> None:
    """Scenario: A service designer is authorized."""
    created = _create_modifier(key="md-authorized")
    assert created.status == 201, created.body


# ---------------------------------------------------------------------------
# Requirement: Archetype and modifier creation are idempotent
# ---------------------------------------------------------------------------


def test_service_catalog__archetype__idempotency_replay_returns_original_result() -> (
    None
):
    """Scenario: Re-submission with the same key returns the original result."""
    first = _create_archetype(key="key-1")
    assert first.status == 201, first.body
    replay = call(
        "POST",
        ARCHETYPES,
        headers={"Idempotency-Key": "key-1"},
        json_body=_archetype_body(),
    )
    assert replay.status == 201, replay.body
    assert replay.body["id"] == first.body["id"]
    assert _collection_count(ARCHETYPES) == 7, "exactly one archetype created"
    assert len(published_envelopes()) == 1, "the replay publishes no second event"
    assert len(reference_dsql().outbox) == 1
    assert len(audit_rows()) == 1


def test_service_catalog__modifier__different_key_same_code_is_409() -> None:
    """Scenario: A different key with the same code conflicts."""
    first = _create_modifier(
        key="key-1", code="powerRedundancy", name="Power redundancy"
    )
    assert first.status == 201, first.body
    second = _create_modifier(
        key="key-2", code="powerRedundancy", name="Power redundancy"
    )
    _assert_tmf_error(second, 409)
    assert second.body["reason"] == "StateConflict"
    assert "powerRedundancy" in second.body["message"]
    assert _collection_count(MODIFIERS) == 9, "no second definition is created"
    assert len(published_envelopes()) == 1


def test_service_catalog__archetype__missing_idempotency_key_is_400() -> None:
    """A create without its required Idempotency-Key is 400 MissingIdempotencyKey."""
    before = _collection_count(ARCHETYPES)
    refused = call("POST", ARCHETYPES, json_body=_archetype_body())
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "MissingIdempotencyKey"
    assert _collection_count(ARCHETYPES) == before


# ---------------------------------------------------------------------------
# Requirement: Archetype and modifier configuration changes are audited
# ---------------------------------------------------------------------------


def test_service_catalog__registry_audit__edit_audited_prior_new_and_correlation_id() -> (
    None
):
    """Scenario: An edit is audited with prior and new values."""
    created = _create_archetype(
        key="ar-audit", code="ship-it", name="Ship and Bill"
    )
    assert created.status == 201, created.body
    archetype_id = created.body["id"]
    patched = _patch(
        f"{ARCHETYPES}/{archetype_id}",
        {"name": "Ship & Bill"},
        **{"X-Correlation-Id": "corr-7"},
    )
    assert patched.status == 200, patched.body
    rows = [row for row in audit_rows() if row["entity_id"] == archetype_id]
    assert len(rows) == 2, "one created and one updated record"
    updated = next(row for row in rows if row["correlation_id"] == "corr-7")
    assert updated["entity_type"] == "archetype"
    assert updated["action"] == "updated"
    assert updated["actor_type"] == "human"
    assert updated["actor_id"]
    assert updated["old_values"]["name"] == "Ship and Bill"
    assert updated["new_values"]["name"] == "Ship & Bill"


def test_service_catalog__registry_audit__entity_type_filters_and_rejected_create() -> (
    None
):
    """Scenarios: The audit trail filters by entity type; a rejected create
    writes no audit record."""
    created = _create_archetype(key="ar-audit-filter")
    assert created.status == 201
    modifier = _create_modifier(key="md-audit-filter")
    assert modifier.status == 201
    for entity_type in ("archetype", "modifier"):
        listed = call("GET", f"{AUDIT_RECORDS}?entityType={entity_type}")
        assert listed.status == 200, listed.body
    refused_filter = call("GET", f"{AUDIT_RECORDS}?entityType=bogusType")
    _assert_tmf_error(refused_filter, 400)
    assert "entityType" in refused_filter.body["message"]

    rows_before = len(audit_rows())
    rejected = _create_modifier(key="md-audit-reject", code="badDomain", allowedValues=[])
    _assert_tmf_error(rejected, 400)
    assert len(audit_rows()) == rows_before, "a rejected create writes no audit record"
    assert {row["entity_type"] for row in audit_rows()} == {"archetype", "modifier"}


# ---------------------------------------------------------------------------
# Requirement: Registry changes are published as events
# ---------------------------------------------------------------------------


def test_service_catalog__registry_events__modifier_retirement_publishes_event() -> (
    None
):
    """Scenario: Modifier retirement publishes an event."""
    created = _create_modifier(
        key="md-event-create", code="surgeProtection", name="Surge protection"
    )
    assert created.status == 201
    modifier_id = created.body["id"]
    retired = _patch(f"{MODIFIERS}/{modifier_id}", {"status": "retired"})
    assert retired.status == 200
    envelopes = published_envelopes()
    assert len(envelopes) == 2
    event = envelopes[-1]
    assert event["type"] == "galaxy.service-catalog.ModifierStateChangeEvent"
    assert event["subject"] == modifier_id
    assert event["data"]["event"]["modifier"]["code"] == "surgeProtection"
    assert event["data"]["event"]["modifier"]["status"] == "retired"
    assert "orderid" not in event


def test_service_catalog__registry_events__content_edit_and_rejected_create_publish_nothing() -> (
    None
):
    """Scenarios: A content edit publishes nothing; a rejected create publishes nothing."""
    pure_id = _archetype_id("pure-service")
    edited = _patch(f"{ARCHETYPES}/{pure_id}", {"name": "Pure Service Archetype"})
    assert edited.status == 200, edited.body
    assert published_envelopes() == []
    assert reference_dsql().outbox == []

    refused = _create_archetype(key="ar-event-dup", code="pure-service")
    _assert_tmf_error(refused, 409)
    assert published_envelopes() == []
    assert reference_dsql().outbox == []


def test_service_catalog__registry_events__registered_listener_receives_event() -> (
    None
):
    """Scenario: A registered listener receives the event.

    The harness wires the real ``OutboxSink`` to a fake hub publisher, so the
    collected envelope is what a hub listener would receive: the archetype id
    as subject and code/status in the payload."""
    created = _create_archetype(key="ar-listener")
    assert created.status == 201, created.body
    delivered = published_envelopes()
    assert len(delivered) == 1
    assert delivered[0]["subject"] == created.body["id"]
    assert delivered[0]["data"]["event"]["archetype"]["code"] == "ship-and-bill"
    assert delivered[0]["data"]["event"]["archetype"]["status"] == "active"


# ---------------------------------------------------------------------------
# Requirement: Archetype resolution is a read-only query
# ---------------------------------------------------------------------------


def test_service_catalog__resolution__valid_specification_resolves_base_pattern() -> (
    None
):
    """Scenario: A valid specification resolves (base pattern, PONR name + stepId)."""
    version_id = str(uuid.uuid4())
    set_product(
        _product_view(
            version_id,
            archetype="managed-hardware-service",
            declarations=_full_managed_declarations(buildRequired="no"),
        )
    )
    resolved = call("GET", f"{RESOLUTION}?productSpecificationVersionId={version_id}")
    assert resolved.status == 200, resolved.body
    body = resolved.body
    assert body["productSpecificationVersionId"] == version_id
    assert body["archetype"]["code"] == "managed-hardware-service"
    assert body["archetype"]["id"] == _archetype_id("managed-hardware-service")
    assert len(body["modifiers"]) == 8
    assert body["matchedVariant"] is None
    assert body["resolvedPattern"]["id"] == _IDS["pattern_managed_hardware_service"]
    assert body["resolvedPattern"]["lifecycleStatus"] == "published"
    assert body["resolvedPattern"]["version"] == 4
    assert body["ponrMilestone"] == {
        "name": "Service activated",
        "stepId": "service-activated",
    }
    assert published_envelopes() == [], "resolution is read-only"
    assert reference_dsql().outbox == []
    assert audit_rows() == []


def test_service_catalog__resolution__selects_the_matching_variant() -> None:
    """Scenario: A matching variant is selected (construction pattern + PONR)."""
    version_id = str(uuid.uuid4())
    set_product(
        _product_view(
            version_id,
            archetype="managed-hardware-service",
            declarations=_full_managed_declarations(buildRequired="yes"),
        )
    )
    resolved = call("GET", f"{RESOLUTION}?productSpecificationVersionId={version_id}")
    assert resolved.status == 200, resolved.body
    body = resolved.body
    assert body["matchedVariant"] is not None
    assert body["matchedVariant"]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert body["matchedVariant"]["pattern"]["id"] == _IDS["pattern_construction"]
    assert body["matchedVariant"]["ponrMilestone"] == "Construction complete"
    assert body["resolvedPattern"]["id"] == _IDS["pattern_construction"]
    assert body["resolvedPattern"]["version"] == 8
    assert body["resolvedPattern"]["lifecycleStatus"] == "published"
    assert body["ponrMilestone"] == {
        "name": "Construction complete",
        "stepId": "construction-complete",
    }


def test_service_catalog__resolution__deterministic_and_no_side_effects() -> None:
    """Scenarios: Resolution is deterministic; Resolution has no side effects."""
    version_id = str(uuid.uuid4())
    set_product(
        _product_view(
            version_id,
            archetype="managed-hardware-service",
            declarations=_full_managed_declarations(buildRequired="yes"),
        )
    )
    first = call("GET", f"{RESOLUTION}?productSpecificationVersionId={version_id}")
    second = call("GET", f"{RESOLUTION}?productSpecificationVersionId={version_id}")
    assert first.status == second.status == 200
    assert first.body == second.body
    before = call("GET", f"{ARCHETYPES}/{_archetype_id('managed-hardware-service')}").body
    assert published_envelopes() == []
    assert reference_dsql().outbox == []
    assert audit_rows() == []
    after = call("GET", f"{ARCHETYPES}/{_archetype_id('managed-hardware-service')}").body
    assert after == before


def test_service_catalog__resolution__query_input_400_404_409_matrix() -> None:
    """Scenarios: unknown id 404; retired archetype 409; stale declaration 409;
    plus the review-focus pin: missing/empty → 400, malformed → 404 naming."""
    # Missing and empty parameter → 400 InvalidInput.
    _assert_tmf_error(call("GET", RESOLUTION), 400)
    missing = call("GET", RESOLUTION)
    assert missing.body["reason"] == "InvalidInput"
    assert "productSpecificationVersionId" in missing.body["message"]
    empty = call("GET", f"{RESOLUTION}?productSpecificationVersionId=")
    _assert_tmf_error(empty, 400)
    assert empty.body["reason"] == "InvalidInput"

    # Malformed (non-UUID) → 404 (ResolutionNotFound response) naming the value.
    malformed = call("GET", f"{RESOLUTION}?productSpecificationVersionId=ps-does-not-exist")
    _assert_tmf_error(malformed, 404)
    assert malformed.body["reason"] == "NotFound"
    assert "ps-does-not-exist" in malformed.body["message"]

    # Unknown canonical UUID → 404 naming the version.
    unknown_id = str(uuid.uuid4())
    unknown = call("GET", f"{RESOLUTION}?productSpecificationVersionId={unknown_id}")
    _assert_tmf_error(unknown, 404)
    assert unknown.body["reason"] == "NotFound"
    assert unknown_id in unknown.body["message"]

    # Stale declaration (a declared value the active definition no longer
    # allows) → 409 StaleDeclaration naming the modifier.
    stale_id = str(uuid.uuid4())
    set_product(
        _product_view(
            stale_id,
            archetype="managed-hardware-service",
            declarations=_full_managed_declarations(install="sneaky"),
        )
    )
    stale = call("GET", f"{RESOLUTION}?productSpecificationVersionId={stale_id}")
    _assert_tmf_error(stale, 409)
    assert stale.body["reason"] == "StaleDeclaration"
    assert "install" in stale.body["message"]

    # Retired archetype → 409 StateConflict naming it.
    pure_id = _archetype_id("pure-service")
    retired = _patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    assert retired.status == 200, retired.body
    events_after_retire = len(published_envelopes())
    active_id = str(uuid.uuid4())
    set_product(
        _product_view(
            active_id,
            archetype="pure-service",
            declarations=(
                ModifierDeclarationView(modifier="billingModel", value="usage"),
                ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=10),
                ModifierDeclarationView(modifier="highAvailability", value="no"),
            ),
        )
    )
    resolved_retired = call(
        "GET", f"{RESOLUTION}?productSpecificationVersionId={active_id}"
    )
    _assert_tmf_error(resolved_retired, 409)
    assert resolved_retired.body["reason"] == "StateConflict"
    assert "pure-service" in resolved_retired.body["message"]
    assert "retired" in resolved_retired.body["message"]
    assert len(published_envelopes()) == events_after_retire


# ---------------------------------------------------------------------------
# Requirement: Archetypes are expressed by published fulfillment patterns
# Requirement: A fulfillment pattern is reserved by one active archetype
# Requirement: Patterns referenced by archetypes are not retired
# ---------------------------------------------------------------------------


def test_service_catalog__pattern_guard__draft_base_pattern_rejected_400() -> None:
    """Scenario: A draft base pattern is rejected."""
    before = _collection_count(ARCHETYPES)
    refused = _create_archetype(
        key="ar-draft-pattern",
        code="internet-backup",
        pattern={"id": str(PATTERN_DRAFT_ID)},
        ponrMilestone="Service activated",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert str(PATTERN_DRAFT_ID) in refused.body["message"]
    assert "draft" in refused.body["message"]
    assert _collection_count(ARCHETYPES) == before


def test_service_catalog__pattern_guard__retired_variant_pattern_rejected_400() -> None:
    """Scenario: A retired variant pattern is rejected."""
    pure_id = _archetype_id("pure-service")
    refused = _patch(
        f"{ARCHETYPES}/{pure_id}",
        {
            "patternVariants": [
                {
                    "condition": [
                        {"modifier": "billingModel", "value": "flatRecurring"}
                    ],
                    "pattern": {"id": str(PATTERN_RETIRED_ID)},
                    "ponrMilestone": "Delivery confirmed",
                }
            ]
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert str(PATTERN_RETIRED_ID) in refused.body["message"]
    assert "retired" in refused.body["message"]
    stored = call("GET", f"{ARCHETYPES}/{pure_id}").body
    assert "patternVariants" not in stored


def test_service_catalog__pattern_guard__published_pattern_is_accepted_201() -> None:
    """Scenario: Published patterns are accepted (create with a valid milestone)."""
    created = _create_archetype(
        key="ar-published",
        code="internet-backup",
        name="Internet Backup",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
    )
    assert created.status == 201, created.body
    read = call("GET", f"{ARCHETYPES}/{created.body['id']}").body
    assert read["pattern"]["id"] == str(PATTERN_DELIVERY_ID)
    assert read["status"] == "active"


def test_service_catalog__pattern_guard__reusing_another_active_archetypes_pattern_400() -> (
    None
):
    """Scenarios: Reusing another active archetype's base pattern is rejected;
    reusing a pattern as another archetype's variant is rejected."""
    # Base reuse: the seeded managed-hardware-service owns its base pattern.
    managed_pattern = _IDS["pattern_managed_hardware_service"]
    refused_base = _create_archetype(
        key="ar-reuse-base",
        code="other-service",
        pattern={"id": managed_pattern},
        ponrMilestone="Service activated",
    )
    _assert_tmf_error(refused_base, 400)
    assert refused_base.body["reason"] == "InvalidInput"
    assert managed_pattern in refused_base.body["message"]
    assert "managed-hardware-service" in refused_base.body["message"]

    # Variant reuse: pure-service adding a variant on shared-connectivity's base.
    shared_pattern = _IDS["pattern_shared_connectivity"]
    pure_id = _archetype_id("pure-service")
    refused_variant = _patch(
        f"{ARCHETYPES}/{pure_id}",
        {
            "patternVariants": [
                {
                    "condition": [
                        {"modifier": "billingModel", "value": "flatRecurring"}
                    ],
                    "pattern": {"id": shared_pattern},
                }
            ]
        },
    )
    _assert_tmf_error(refused_variant, 400)
    assert refused_variant.body["reason"] == "InvalidInput"
    assert shared_pattern in refused_variant.body["message"]
    assert "shared-connectivity" in refused_variant.body["message"]


def test_service_catalog__pattern_guard__distinct_published_pattern_version_accepted() -> (
    None
):
    """Scenario: A distinct published pattern version is accepted (both active)."""
    created = _create_archetype(
        key="ar-distinct",
        code="ship-and-bill",
        name="Ship & Bill",
        pattern={"id": str(PATTERN_BUILD_APPROVED_ID)},
        ponrMilestone="Build approved",
    )
    assert created.status == 201, created.body
    pure = call("GET", f"{ARCHETYPES}/{_archetype_id('pure-service')}").body
    new = call("GET", f"{ARCHETYPES}/{created.body['id']}").body
    assert pure["status"] == new["status"] == "active"


def test_service_catalog__pattern_guard__retiring_base_and_variant_patterns_refused() -> (
    None
):
    """Scenarios: Retiring an archetype's base pattern is refused; retiring an
    archetype variant pattern is refused."""
    for pattern_id, archetype_code in (
        (_IDS["pattern_managed_hardware_service"], "managed-hardware-service"),
        (_IDS["pattern_construction"], "managed-hardware-service"),
    ):
        refused = _patch(
            f"{PATTERNS}/{pattern_id}", {"lifecycleStatus": "retired"}
        )
        _assert_tmf_error(refused, 409)
        assert refused.body["reason"] == "StateConflict"
        assert archetype_code in refused.body["message"]
        after = call("GET", f"{PATTERNS}/{pattern_id}").body
        assert after["lifecycleStatus"] == "published"
    assert all(
        envelope["type"]
        != "galaxy.service-catalog.FulfillmentPatternStateChangeEvent"
        for envelope in published_envelopes()
    )


# ---------------------------------------------------------------------------
# Requirement: Pattern variants bind modifier conditions
# Requirement: Variant conditions within an archetype are disjoint
# Requirement: A pattern referenced by an archetype carries one named PONR milestone
# Requirement: The soft PONR milestone is configurable per archetype and modifier
# ---------------------------------------------------------------------------


def test_service_catalog__variant__valid_variant_stored_and_readable() -> None:
    """Scenario: A valid variant is stored and readable."""
    created = _create_archetype(
        key="ar-variant",
        code="variant-service",
        name="Variant Service",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
        applicableModifiers=["billingModel", "buildRequired"],
        patternVariants=[
            {
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
                "pattern": {"id": str(PATTERN_CONSTRUCTION_ID)},
                "ponrMilestone": "Construction complete",
            }
        ],
    )
    assert created.status == 201, created.body
    read = call("GET", f"{ARCHETYPES}/{created.body['id']}").body
    variants = read["patternVariants"]
    assert len(variants) == 1
    assert variants[0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert variants[0]["pattern"]["id"] == str(PATTERN_CONSTRUCTION_ID)
    assert variants[0]["ponrMilestone"] == "Construction complete"


def test_service_catalog__variant__condition_validation_rejects_400() -> None:
    """Scenarios: condition on non-applicable modifier; integer modifier;
    disallowed value; empty condition — each a 400 naming the offender."""
    pure_id = _archetype_id("pure-service")
    cases = [
        # (condition, pattern, override, expected substring)
        (
            [{"modifier": "delivery", "value": "onNet"}],
            {"id": str(PATTERN_DELIVERY_ID)},
            "Delivery confirmed",
            "delivery",
        ),
        (
            [{"modifier": "quantitySeat", "value": "5"}],
            {"id": str(PATTERN_DELIVERY_ID)},
            "Delivery confirmed",
            "quantitySeat",
        ),
        (
            [{"modifier": "billingModel", "value": "sneaky"}],
            {"id": str(PATTERN_DELIVERY_ID)},
            "Delivery confirmed",
            "sneaky",
        ),
    ]
    for condition, pattern, override, expected in cases:
        refused = _patch(
            f"{ARCHETYPES}/{pure_id}",
            {
                "patternVariants": [
                    {
                        "condition": condition,
                        "pattern": pattern,
                        "ponrMilestone": override,
                    }
                ]
            },
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
        assert expected in refused.body["message"], refused.body
    # Empty condition is rejected as a payload violation naming the condition.
    empty_condition = _create_archetype(
        key="ar-empty-condition",
        code="empty-condition",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
        patternVariants=[{"condition": [], "pattern": {"id": str(PATTERN_DELIVERY_ID)}}],
    )
    _assert_tmf_error(empty_condition, 400)
    assert "condition" in empty_condition.body["message"].lower()


def test_service_catalog__variant__overlapping_conditions_rejected_and_disjoint_accepted() -> (
    None
):
    """Scenarios: overlapping conditions rejected (naming both and the shared
    modifier); narrower overlap rejected; disjoint conditions accepted."""
    overlapping = _create_archetype(
        key="ar-overlap",
        code="overlap-service",
        name="Overlap Service",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
        applicableModifiers=["billingModel", "buildRequired", "delivery"],
        patternVariants=[
            {
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
                "pattern": {"id": str(PATTERN_CONSTRUCTION_ID)},
                "ponrMilestone": "Construction complete",
            },
            {
                "condition": [{"modifier": "delivery", "value": "offNet"}],
                "pattern": {"id": str(PATTERN_BUILD_APPROVED_ID)},
                "ponrMilestone": "Build approved",
            },
        ],
    )
    _assert_tmf_error(overlapping, 400)
    assert overlapping.body["reason"] == "InvalidInput"
    assert "can both match" in overlapping.body["message"]
    assert "buildRequired" in overlapping.body["message"]
    assert "delivery" in overlapping.body["message"]
    assert _collection_count(ARCHETYPES) == 6

    narrower = _create_archetype(
        key="ar-narrow",
        code="narrow-service",
        name="Narrow Service",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
        applicableModifiers=["billingModel", "buildRequired", "delivery"],
        patternVariants=[
            {
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
                "pattern": {"id": str(PATTERN_CONSTRUCTION_ID)},
                "ponrMilestone": "Construction complete",
            },
            {
                "condition": [
                    {"modifier": "buildRequired", "value": "yes"},
                    {"modifier": "delivery", "value": "offNet"},
                ],
                "pattern": {"id": str(PATTERN_BUILD_APPROVED_ID)},
                "ponrMilestone": "Build approved",
            },
        ],
    )
    _assert_tmf_error(narrower, 400)
    assert "can both match" in narrower.body["message"]
    assert "buildRequired" in narrower.body["message"]

    disjoint = _create_archetype(
        key="ar-disjoint",
        code="disjoint-service",
        name="Disjoint Service",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
        applicableModifiers=["billingModel", "buildRequired"],
        patternVariants=[
            {
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
                "pattern": {"id": str(PATTERN_CONSTRUCTION_ID)},
                "ponrMilestone": "Construction complete",
            },
            {
                "condition": [{"modifier": "buildRequired", "value": "no"}],
                "pattern": {"id": str(PATTERN_CONSTRUCTION_ID)},
                "ponrMilestone": "Construction complete",
            },
        ],
    )
    assert disjoint.status == 201, disjoint.body
    read = call("GET", f"{ARCHETYPES}/{disjoint.body['id']}").body
    assert len(read["patternVariants"]) == 2


def test_service_catalog__pattern_ponr__invalid_patterns_rejected_400() -> None:
    """Scenarios: pattern without a PONR step; two PONR steps; unnamed PONR
    step — each a 400 naming the pattern (and offending step)."""
    cases = [
        (PATTERN_NO_PONR_ID, "no-ponr", None, "no PONR-flagged step"),
        (PATTERN_TWO_PONR_ID, "two-ponr", None, "more than one PONR-flagged"),
        (PATTERN_UNNAMED_PONR_ID, "unnamed-ponr", "'a'", "has no name"),
    ]
    for pattern_id, label, step_fragment, expected in cases:
        refused = _create_archetype(
            key=f"ar-ponr-{label}",
            code=f"ponr-{label}",
            name="PONR Test",
            pattern={"id": str(pattern_id)},
            ponrMilestone="Delivery confirmed",
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
        assert str(pattern_id) in refused.body["message"]
        assert expected in refused.body["message"], refused.body
        if step_fragment is not None:
            assert step_fragment in refused.body["message"]
    assert _collection_count(ARCHETYPES) == 6


def test_service_catalog__milestone__mismatch_and_override_rules() -> None:
    """Scenarios: default milestone not naming the base PONR step rejected;
    variant with a different PONR needs an override; matching override
    accepted."""
    mismatch = _create_archetype(
        key="ar-milestone-mismatch",
        code="milestone-mismatch",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Install scheduled",
    )
    _assert_tmf_error(mismatch, 400)
    assert "Install scheduled" in mismatch.body["message"]
    assert str(PATTERN_DELIVERY_ID) in mismatch.body["message"]
    assert "Delivery confirmed" in mismatch.body["message"]

    missing_override = _create_archetype(
        key="ar-missing-override",
        code="missing-override",
        name="Missing Override",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
        applicableModifiers=["billingModel", "buildRequired"],
        patternVariants=[
            {
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
                "pattern": {"id": str(PATTERN_CONSTRUCTION_ID)},
            }
        ],
    )
    _assert_tmf_error(missing_override, 400)
    assert "Delivery confirmed" in missing_override.body["message"]
    assert str(PATTERN_CONSTRUCTION_ID) in missing_override.body["message"]

    accepted = _create_archetype(
        key="ar-with-override",
        code="with-override",
        name="With Override",
        pattern={"id": str(PATTERN_DELIVERY_ID)},
        ponrMilestone="Delivery confirmed",
        applicableModifiers=["billingModel", "buildRequired"],
        patternVariants=[
            {
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
                "pattern": {"id": str(PATTERN_CONSTRUCTION_ID)},
                "ponrMilestone": "Construction complete",
            }
        ],
    )
    assert accepted.status == 201, accepted.body
    read = call("GET", f"{ARCHETYPES}/{accepted.body['id']}").body
    assert read["patternVariants"][0]["ponrMilestone"] == "Construction complete"


# ---------------------------------------------------------------------------
# No DELETE route exists (V-2)
# ---------------------------------------------------------------------------


def test_service_catalog__registry_routes__delete_and_put_answer_404_and_write_nothing() -> (
    None
):
    """V-2: DELETE/PUT (and non-GET resolution methods) are TMF 404 — no
    handler runs, nothing is stored, no audit and no event."""
    archetype_id = _archetype_id("pure-service")
    modifier_id = _modifier_id("install")
    targets = [
        ("DELETE", f"{ARCHETYPES}/{archetype_id}"),
        ("PUT", f"{ARCHETYPES}/{archetype_id}"),
        ("DELETE", ARCHETYPES),
        ("PUT", ARCHETYPES),
        ("DELETE", f"{MODIFIERS}/{modifier_id}"),
        ("PUT", f"{MODIFIERS}/{modifier_id}"),
        ("DELETE", MODIFIERS),
        ("PUT", MODIFIERS),
        ("POST", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
        ("PUT", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
        ("PATCH", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
        ("DELETE", f"{RESOLUTION}?productSpecificationVersionId={uuid.uuid4()}"),
    ]
    for method, path in targets:
        refused = call(
            method,
            path,
            headers={"Idempotency-Key": "key-negative-route"},
            json_body={"code": "x", "name": "x"},
        )
        _assert_tmf_error(refused, 404)
    assert _collection_count(ARCHETYPES) == 6
    assert _collection_count(MODIFIERS) == 8
    assert audit_rows() == []
    assert published_envelopes() == []
    assert reference_dsql().outbox == []
