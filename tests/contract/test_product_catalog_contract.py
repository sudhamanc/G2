"""Contract test: the product-catalog API vs contracts/openapi/product-catalog.yaml.

Task 7.1 of add-product-catalog. Schemathesis drives the real
``product_catalog.router.handler`` (via the WSGI adapter in
``product_catalog_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``ProductSpecification`` resource schemas, the
TMF630 conventions (``offset``/``limit`` paging with ``X-Total-Count`` /
``X-Result-Count``, ``fields=`` selection, ``application/merge-patch+json``,
``Idempotency-Key`` on create/serviceLink) and the closed create/update
payloads (``additionalProperties: false`` — TM-01).

The harness runs a **healthy catalog-manager** configuration (see
``product_catalog_wsgi.py``): a verified catalogManager caller is injected in
place of JWT verification and the policy client returns ``ALLOW`` by default.
The paths that are therefore **unreachable in this harness** — and covered by
the unit suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/product-catalog/tests/test_router.py``
  (``test_missing_token_returns_401_tmf_error``) covers the router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the audit behaviour is covered by
  ``packages/py-common/tests/test_policy.py`` and
  ``services/product-catalog/tests/test_specifications.py``.

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/
503), the TM-01 merge-patch allowlist (unknown/immutable keys → 400 naming
the key on a draft **and** on an active version), TM-03 (``X-Correlation-Id``
> 128 → 400), the idempotency behaviour on create/serviceLink, the paging
headers, ``fields=``, the delete guards and the event envelope invariants.

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract -q

After the dev deployment (task 9.1/9.2) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/product-catalog.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-ProductCatalog"]["ApiEndpoint"])')" \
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
from product_catalog_wsgi import (
    SPEC_ACTIVE_ID,
    SPEC_DRAFT_ID,
    SPEC_REFERENCED_ID,
    SPEC_TEST_ID,
    app,
    call,
    dsql,
    published_envelopes,
    reset_harness,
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

BASE = "/tmf-api/productCatalogManagement/v5"
COLLECTION = f"{BASE}/productSpecification"


def _item(id_: str) -> str:
    return f"{COLLECTION}/{id_}"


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

    Every create/serviceLink command carries the contract-required
    ``Idempotency-Key`` header, so the idempotency gateway persists its records
    here. The table name is module-private (``galaxy-idempotency-pc-contract``)
    and isolated from the identity harness's table; the env var is restored on
    teardown so the identity contract module keeps its own configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    table = "galaxy-idempotency-pc-contract"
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
    """Fresh seeded DSQL + an empty idempotency table before every test.

    Each parametrized test is one operation; giving it a clean inventory and an
    empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the health/identity/event-hub contract
#: tests, which have their own table configuration; the flag keeps the hook a
#: no-op there instead of letting boto3 reach real AWS or clear their store.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside that
    one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored 201 for the invalid body, tripping ST201 even though the handler
    correctly rejects it. Clearing the store per case makes every generated
    case evaluate independently, which is what a conformance suite needs —
    idempotency replay semantics are covered by the explicit tests below and
    the unit tests, not here.

    Gated on ``_moto_idempotency_active``: the hook is global, so it also fires
    for the other contract test modules, which have no moto mock under this
    module's table name.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


# The harness serves the contract at /openapi.json (see product_catalog_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(product_catalog=schema)
def test_product_catalog_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``ProductSpecification``, ``ProductSpecificationCollection``,
    ``ProductSpecCharacteristic``, ``ServiceLink``) on success responses —
    including the paging headers (``X-Total-Count`` / ``X-Result-Count``), the
    ``Location`` header on create, and the closed create/update payloads
    (``additionalProperties: false`` — TM-01: a generated unknown key must be
    answered with a declared status, never silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/product-catalog/tests/test_router.py``).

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
    this API. (1) The item operations (GET/PATCH/DELETE/serviceLink) take a
    generated ``{id}`` that references no seeded resource, and the handler
    correctly answers a TMF 404; (2) ``fields=`` is a free-form string whose
    allow-list the handler enforces (an unknown attribute is a correct 400);
    (3) the create payload is closed and domain-validated — a schema-valid
    body can still carry a contradictory characteristic range or an
    immutable-after-creation key, which the handler correctly rejects. The
    referential and domain validation is covered by the explicit tests below
    and ``services/product-catalog/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# ===========================================================================
# Explicit shape tests — the deterministic cases the generated suite cannot
# guarantee (every error status, TM-01, TM-03, idempotency, paging, fields=,
# delete guards, event envelope). Each maps to a spec-delta scenario or a
# threat-model mitigation (see factory/test-report.md).
# ===========================================================================


def _assert_tmf_error(result, status: int) -> None:
    """The TMF ``Error`` shape: declared status, non-empty ``code``/``reason``."""
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _collection_count() -> int:
    result = call("GET", COLLECTION)
    assert result.status == 200
    return int(result.headers["x-total-count"])


# ---------------------------------------------------------------------------
# Requirement: Product specification management follows TMF620/TMF630
# ---------------------------------------------------------------------------


def test_product_catalog__create_and_retrieve__returns_201_location_and_reads_back() -> (
    None
):
    """Scenario: Create and retrieve a product specification."""
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-create-1"},
        json_body={"name": "Broadband Pro", "description": "Residential broadband."},
    )
    assert created.status == 201
    assert created.headers.get("location"), "201 must carry a Location header"
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "ProductSpecification"
    assert body["lifecycleStatus"] == "draft", "creation always starts in draft"
    assert body["version"] == 1
    read = call("GET", _item(body["id"]))
    assert read.status == 200
    assert read.body["id"] == body["id"]
    assert read.body["name"] == "Broadband Pro"


def test_product_catalog__collection_retrieval__paginated_with_totals() -> None:
    """Scenario: Collection retrieval is paginated with totals."""
    page = call("GET", f"{COLLECTION}?offset=0&limit=2")
    assert page.status == 200
    assert len(page.body) == 2
    assert page.headers["x-total-count"] == "4"  # the seeded inventory
    assert page.headers["x-result-count"] == "2"
    second = call("GET", f"{COLLECTION}?offset=2&limit=10")
    assert len(second.body) == 2
    assert second.headers["x-total-count"] == "4"
    assert second.headers["x-result-count"] == "2"
    # The two pages are disjoint and together cover the collection.
    first_ids = {item["id"] for item in page.body}
    second_ids = {item["id"] for item in second.body}
    assert not first_ids & second_ids
    assert len(first_ids | second_ids) == 4


def test_product_catalog__partial_update__merge_patch_changes_only_description() -> (
    None
):
    """Scenario: Partial update via merge-patch."""
    before = call("GET", _item(str(SPEC_DRAFT_ID))).body
    patched = call(
        "PATCH",
        _item(str(SPEC_DRAFT_ID)),
        json_body={"description": "Revised description for the draft version."},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200
    assert patched.body["description"] == "Revised description for the draft version."
    # Every other field is unchanged.
    for key in ("id", "name", "lifecycleStatus", "version", "familyName", "href"):
        assert patched.body[key] == before[key], f"{key} must be unchanged"


def test_product_catalog__reading_unknown__returns_tmf_404() -> None:
    """Scenario: Reading an unknown specification returns a TMF 404."""
    _assert_tmf_error(call("GET", _item("ps-does-not-exist")), 404)
    import uuid

    _assert_tmf_error(call("GET", _item(str(uuid.uuid4()))), 404)


def test_product_catalog__invalid_creation_payload__rejected_400_nothing_created() -> (
    None
):
    """Scenario: Invalid creation payload is rejected."""
    before = _collection_count()
    _assert_tmf_error(
        call(
            "POST",
            COLLECTION,
            headers={"Idempotency-Key": "key-no-name"},
            json_body={"description": "no name here"},
        ),
        400,
    )
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__collection_filterable__lifecycle_state() -> None:
    """Scenario: Collection is filterable by lifecycle state."""
    result = call("GET", f"{COLLECTION}?lifecycleStatus=test")
    assert result.status == 200
    assert len(result.body) == 1
    assert all(item["lifecycleStatus"] == "test" for item in result.body)
    assert result.body[0]["id"] == str(SPEC_TEST_ID)
    # The name filter is exact-match too.
    by_name = call("GET", f"{COLLECTION}?name=Connectivity%20DIA")
    assert by_name.status == 200
    assert len(by_name.body) == 2


# ---------------------------------------------------------------------------
# Requirement: Versioned product specifications
# ---------------------------------------------------------------------------


def test_product_catalog__versioning__new_version_does_not_mutate_old() -> None:
    """Scenario: New version does not mutate the old one."""
    v1 = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    assert v1["lifecycleStatus"] == "active"
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-v2"},
        json_body={
            "name": "OTT Security + DIA Bundle",
            "familyName": "OTT Security + DIA Bundle",
            "description": "Version 2 — bandwidth ceiling raised to 2000 Mbps.",
        },
    )
    assert created.status == 201
    v2 = created.body
    assert v2["id"] != v1["id"], "version 2 is a distinct resource"
    assert v2["version"] == 2, "the server assigns max+1 within the family"
    assert v2["lifecycleStatus"] == "draft"
    # Walk v2 to active (draft → test → active).
    for target in ("test", "active"):
        step = call(
            "PATCH",
            _item(v2["id"]),
            json_body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        assert step.status == 200
        assert step.body["lifecycleStatus"] == target
    # Version 1 remains readable with its original content unchanged.
    after = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    for key in (
        "id",
        "name",
        "description",
        "lifecycleStatus",
        "version",
        "familyName",
    ):
        assert after[key] == v1[key], f"version 1 must be unchanged ({key})"
    assert after["characteristics"] == v1["characteristics"]


def test_product_catalog__editing_active__refused_409_immutable() -> None:
    """Scenario: Editing an active version in place is refused."""
    before = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    refused = call(
        "PATCH",
        _item(str(SPEC_ACTIVE_ID)),
        json_body={
            "characteristics": [
                {"name": "bandwidthMbps", "valueType": "integer", "required": False}
            ]
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert "immutable" in refused.body["message"].lower()
    assert "new draft version" in refused.body["message"].lower()
    after = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    assert after["characteristics"] == before["characteristics"]


def test_product_catalog__deleting_referenced__fails_409_still_readable() -> None:
    """Scenario: Deleting a referenced specification fails."""
    refused = call("DELETE", _item(str(SPEC_REFERENCED_ID)))
    _assert_tmf_error(refused, 409)
    still = call("GET", _item(str(SPEC_REFERENCED_ID)))
    assert still.status == 200, "a referenced specification stays readable"


def test_product_catalog__deleting_unreferenced_draft__succeeds_204_then_404() -> None:
    """Scenario: Deleting an unreferenced draft specification succeeds."""
    deleted = call("DELETE", _item(str(SPEC_DRAFT_ID)))
    assert deleted.status == 204
    _assert_tmf_error(call("GET", _item(str(SPEC_DRAFT_ID))), 404)


def test_product_catalog__deleting_active__refused_409() -> None:
    """An active version is not deletable (retire it instead)."""
    _assert_tmf_error(call("DELETE", _item(str(SPEC_ACTIVE_ID))), 409)


# ---------------------------------------------------------------------------
# Requirement: Lifecycle changes are published as events
# ---------------------------------------------------------------------------


def test_product_catalog__activation_publishes_event__one_envelope_same_transaction() -> (
    None
):
    """Scenario: Activation publishes an event (the catalog-side legs)."""
    result = call(
        "PATCH",
        _item(str(SPEC_TEST_ID)),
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
        == "galaxy.product-catalog.ProductSpecificationStateChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:product-catalog"
    assert envelope["subject"] == str(SPEC_TEST_ID), "subject = the version id"
    assert envelope["correlationid"] == "corr-1"
    assert "orderid" not in envelope, "a non-order event carries no orderid"
    assert envelope["data"]["eventId"] == envelope["id"]
    assert (
        envelope["data"]["event"]["productSpecification"]["lifecycleStatus"] == "active"
    )
    # The outbox row was written in the same transaction as the state change
    # and marked published after the (fake) hub accepted it.
    rows = dsql().tables.get("product_catalog_outbox", [])
    assert len(rows) == 1
    assert rows[0]["id"] == envelope["id"]
    assert rows[0]["published_at"] is not None


def test_product_catalog__rejected_transition__publishes_no_event() -> None:
    """Scenario: A rejected transition publishes no event."""
    refused = call(
        "PATCH",
        _item(str(SPEC_DRAFT_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert published_envelopes() == [], "a rejected transition publishes nothing"
    assert dsql().tables.get("product_catalog_outbox", []) == []
    state = call("GET", _item(str(SPEC_DRAFT_ID))).body
    assert state["lifecycleStatus"] == "draft"


# ---------------------------------------------------------------------------
# Requirement: Product specification lifecycle transitions are enforced
# ---------------------------------------------------------------------------


def test_product_catalog__lifecycle_progression__valid_transitions_succeed() -> None:
    """Scenario: Valid lifecycle progression (draft → test → active)."""
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-progression"},
        json_body={"name": "Progression Spec"},
    )
    assert created.status == 201
    spec_id = created.body["id"]
    for target in ("test", "active"):
        step = call(
            "PATCH",
            _item(spec_id),
            json_body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        assert step.status == 200
        assert step.body["lifecycleStatus"] == target
    read = call("GET", _item(spec_id)).body
    assert read["lifecycleStatus"] == "active"


def test_product_catalog__invalid_transition__rejected_409_state_unchanged() -> None:
    """Scenario: Invalid transition is rejected (draft → retired)."""
    refused = call(
        "PATCH",
        _item(str(SPEC_DRAFT_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    state = call("GET", _item(str(SPEC_DRAFT_ID))).body
    assert state["lifecycleStatus"] == "draft"


def test_product_catalog__backwards_transition__rejected_409() -> None:
    """Scenario: Moving backwards is rejected (active → test)."""
    refused = call(
        "PATCH",
        _item(str(SPEC_ACTIVE_ID)),
        json_body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    state = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    assert state["lifecycleStatus"] == "active"


def test_product_catalog__retired_terminal__cannot_reactivate() -> None:
    """Scenario: A retired version cannot be reactivated."""
    retired = call(
        "PATCH",
        _item(str(SPEC_ACTIVE_ID)),
        json_body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    assert retired.status == 200
    assert retired.body["lifecycleStatus"] == "retired"
    refused = call(
        "PATCH",
        _item(str(SPEC_ACTIVE_ID)),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    state = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    assert state["lifecycleStatus"] == "retired"


# ---------------------------------------------------------------------------
# Requirement: Characteristic definitions are typed and validated
# ---------------------------------------------------------------------------


def test_product_catalog__characteristics__constrained_stored_readable() -> None:
    """Scenario: A constrained characteristic is stored and readable."""
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-bandwidth"},
        json_body={
            "name": "OTT Security + DIA Bundle",
            "characteristics": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "required": True,
                    "cardinality": {"min": 1, "max": 1},
                    "constraints": {"minValue": 10, "maxValue": 1000},
                }
            ],
        },
    )
    assert created.status == 201
    read = call("GET", _item(created.body["id"])).body
    (characteristic,) = read["characteristics"]
    assert characteristic["name"] == "bandwidthMbps"
    assert characteristic["valueType"] == "integer"
    assert characteristic["required"] is True
    assert characteristic["cardinality"] == {"min": 1, "max": 1}
    assert characteristic["constraints"]["minValue"] == 10
    assert characteristic["constraints"]["maxValue"] == 1000


def test_product_catalog__characteristics__unsupported_value_type_400_naming() -> None:
    """Scenario: An unsupported value type is rejected."""
    before = _collection_count()
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-image-type"},
        json_body={
            "name": "Bad Type Spec",
            "characteristics": [{"name": "logoFile", "valueType": "image"}],
        },
    )
    _assert_tmf_error(refused, 400)
    assert "logoFile" in refused.body["message"], "the message names the offender"
    assert "image" in refused.body["message"]
    assert _collection_count() == before, "nothing is stored"


def test_product_catalog__characteristics__contradictory_range_400_naming() -> None:
    """Scenario: A contradictory range is rejected."""
    before = _collection_count()
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-bad-range"},
        json_body={
            "name": "Bad Range Spec",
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
    assert "bandwidthMbps" in refused.body["message"], "the message names the offender"
    assert _collection_count() == before, "nothing is stored"


# ---------------------------------------------------------------------------
# Requirement: Product specifications link to service specifications
# ---------------------------------------------------------------------------


def test_product_catalog__service_link__links_and_readable() -> None:
    """Scenario: Linking to a service specification."""
    linked = call(
        "POST",
        f"{_item(str(SPEC_DRAFT_ID))}/serviceLink",
        headers={"Idempotency-Key": "key-link-1"},
        json_body={
            "serviceSpecification": {
                "id": "ss-connectivity",
                "@type": "ServiceSpecification",
            },
            "role": "CFS",
        },
    )
    assert linked.status == 200
    assert any(
        link["serviceSpecification"].get("id") == "ss-connectivity"
        and link["role"] == "CFS"
        for link in linked.body["serviceLinks"]
    )
    read = call("GET", _item(str(SPEC_DRAFT_ID))).body
    assert any(
        link["serviceSpecification"].get("id") == "ss-connectivity"
        and link["role"] == "CFS"
        for link in read["serviceLinks"]
    )


def test_product_catalog__service_link__empty_reference_400() -> None:
    """Scenario: Linking without a reference fails."""
    refused = call(
        "POST",
        f"{_item(str(SPEC_DRAFT_ID))}/serviceLink",
        headers={"Idempotency-Key": "key-link-empty"},
        json_body={
            "serviceSpecification": {"@type": "ServiceSpecification"},
            "role": "CFS",
        },
    )
    _assert_tmf_error(refused, 400)
    read = call("GET", _item(str(SPEC_DRAFT_ID))).body
    assert read["serviceLinks"] == [], "no link is stored"


def test_product_catalog__service_link__unknown_role_400() -> None:
    """Scenario: Linking with an unknown role fails."""
    refused = call(
        "POST",
        f"{_item(str(SPEC_DRAFT_ID))}/serviceLink",
        headers={"Idempotency-Key": "key-link-xfs"},
        json_body={
            "serviceSpecification": {"id": "ss-connectivity"},
            "role": "XFS",
        },
    )
    _assert_tmf_error(refused, 400)
    read = call("GET", _item(str(SPEC_DRAFT_ID))).body
    assert read["serviceLinks"] == [], "no link is stored"


# ---------------------------------------------------------------------------
# Requirement: Catalog mutations require the catalog-manager role
# ---------------------------------------------------------------------------


def test_product_catalog__authorization__caller_without_role_forbidden_403() -> None:
    """Scenario: A caller without the role is forbidden (Cedar deny)."""
    before = _collection_count()
    set_policy(decision="EXPLICIT_DENY")
    _assert_tmf_error(
        call(
            "POST",
            COLLECTION,
            headers={"Idempotency-Key": "key-denied"},
            json_body={"name": "Denied Spec"},
        ),
        403,
    )
    assert _collection_count() == before, "a denied mutation changes nothing"


def test_product_catalog__authorization__missing_token_401() -> None:
    """Scenario: A caller without a token is unauthorized."""
    before = _collection_count()
    _assert_tmf_error(
        call(
            "POST",
            COLLECTION,
            headers={"Authorization": None, "Idempotency-Key": "key-no-token"},
            json_body={"name": "No Token Spec"},
        ),
        401,
    )
    # Reads are protected too.
    _assert_tmf_error(call("GET", COLLECTION, headers={"Authorization": None}), 401)
    assert _collection_count() == before, "nothing is created"


def test_product_catalog__authorization__catalog_manager_authorized_201() -> None:
    """Scenario: A catalog manager is authorized."""
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-authorized"},
        json_body={"name": "Authorized Spec"},
    )
    assert created.status == 201
    assert created.body["name"] == "Authorized Spec"


def test_product_catalog__policy_unavailable__fails_closed_503() -> None:
    """A mutation with the policy service unavailable fails closed (503)."""
    before = _collection_count()
    set_policy(raises=RuntimeError("VP timeout"))
    _assert_tmf_error(
        call(
            "POST",
            COLLECTION,
            headers={"Idempotency-Key": "key-vp-outage"},
            json_body={"name": "Outage Spec"},
        ),
        503,
    )
    assert _collection_count() == before, "fail closed — nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Duplicate creation requests return the original result
# ---------------------------------------------------------------------------


def test_product_catalog__idempotency__same_key_returns_original_result() -> None:
    """Scenario: Re-submission with the same key returns the original result."""
    payload = {"name": "Idempotent Spec", "description": "First submission."}
    first = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-1"}, json_body=payload
    )
    assert first.status == 201
    original_id = first.body["id"]
    replay = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-1"}, json_body=payload
    )
    assert replay.status == 201, "the original result is returned"
    assert replay.body["id"] == original_id, "the same resource id"
    # Exactly one specification exists for that request.
    matches = [
        item
        for item in call("GET", f"{COLLECTION}?name=Idempotent%20Spec&limit=1000").body
        if item["name"] == "Idempotent Spec"
    ]
    assert len(matches) == 1


def test_product_catalog__idempotency__different_keys_create_separate() -> None:
    """Scenario: Different keys create separate specifications."""
    payload = {"name": "Twin Spec"}
    first = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-a"}, json_body=payload
    )
    second = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-b"}, json_body=payload
    )
    assert first.status == 201
    assert second.status == 201
    assert first.body["id"] != second.body["id"]


def test_product_catalog__idempotency__missing_key_on_create_400() -> None:
    """A creation command without its required Idempotency-Key is a 400."""
    result = call("POST", COLLECTION, json_body={"name": "No Key Spec"})
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


def test_product_catalog__idempotency__missing_key_on_service_link_400() -> None:
    """A serviceLink command without its required Idempotency-Key is a 400."""
    result = call(
        "POST",
        f"{_item(str(SPEC_DRAFT_ID))}/serviceLink",
        json_body={"serviceSpecification": {"id": "ss-x"}, "role": "RFS"},
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


# ---------------------------------------------------------------------------
# Threat-model mitigations: TM-01 (merge-patch allowlist), TM-03 (correlation
# id bound), plus the TMF630 conventions (paging, fields=).
# ---------------------------------------------------------------------------


def test_product_catalog__merge_patch_allowlist__unknown_key_400_draft_and_active() -> (
    None
):
    """TM-01: unknown/immutable keys → 400 naming the key, in every state.

    ``PATCH {familyName: "x"}`` and ``{version: 99}`` are 400 on a draft
    **and** on an active version — never a 409, never applied. The create
    payload is closed the same way (``lifecycleStatus`` on create → 400).
    """
    for key, value in (("familyName", "x"), ("version", 99)):
        on_draft = call(
            "PATCH",
            _item(str(SPEC_DRAFT_ID)),
            json_body={key: value},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(on_draft, 400)
        assert key in on_draft.body["message"], "the message names the offending key"
        on_active = call(
            "PATCH",
            _item(str(SPEC_ACTIVE_ID)),
            json_body={key: value},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(on_active, 400)  # 400, never the state-based 409
        assert key in on_active.body["message"]
    # Nothing was applied.
    draft = call("GET", _item(str(SPEC_DRAFT_ID))).body
    assert draft["familyName"] == "Connectivity DIA"
    assert draft["version"] == 1
    active = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    assert active["familyName"] == "OTT Security + DIA Bundle"
    assert active["version"] == 1
    # The create payload is closed too: lifecycleStatus on create → 400.
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-create-lifecycle"},
        json_body={"name": "Closed Payload", "lifecycleStatus": "draft"},
    )
    _assert_tmf_error(refused, 400)
    assert "lifecycleStatus" in refused.body["message"]


def test_product_catalog__correlation_id__longer_than_128_400() -> None:
    """TM-03: an X-Correlation-Id longer than 128 characters is a 400."""
    refused = call("GET", COLLECTION, headers={"X-Correlation-Id": "x" * 129})
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    # At the bound it is accepted.
    accepted = call("GET", COLLECTION, headers={"X-Correlation-Id": "x" * 128})
    assert accepted.status == 200


def test_product_catalog__fields__projection_and_unknown_attribute_400() -> None:
    """TMF630 ``fields=`` selection; an unknown attribute is a 400."""
    page = call("GET", f"{COLLECTION}?fields=name&limit=10")
    assert page.status == 200
    for item in page.body:
        # Identity + required fields always survive the projection.
        assert {
            "id",
            "href",
            "@type",
            "name",
            "lifecycleStatus",
            "version",
            "familyName",
        } <= set(item)
        assert "description" not in item
    one = call("GET", f"{_item(str(SPEC_ACTIVE_ID))}?fields=name,lifecycleStatus")
    assert one.status == 200
    assert one.body["name"] and one.body["lifecycleStatus"]
    refused = call("GET", f"{COLLECTION}?fields=bogusAttribute")
    _assert_tmf_error(refused, 400)
    assert "bogusAttribute" in refused.body["message"]
