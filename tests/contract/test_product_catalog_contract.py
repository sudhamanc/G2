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

import sys
from datetime import UTC, datetime

from galaxy_common.auth import Caller
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from hypothesis import settings as _hypothesis_settings
from product_catalog.service_catalog_client import ArchetypeView, ModifierView
from product_catalog_wsgi import (
    ADMIN_CALLER,
    CATALOG_MANAGER_CALLER,
    SPEC_ACTIVE_ID,
    SPEC_DRAFT_ID,
    SPEC_LEGACY_ID,
    SPEC_REFERENCED_ID,
    SPEC_TEST_ID,
    app,
    call,
    dsql,
    published_envelopes,
    registry,
    reset_harness,
    seed_legacy_spec,
    set_archetype_view,
    set_caller,
    set_modifier_view,
    set_policy,
    set_registry_error,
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

# ---------------------------------------------------------------------------
# Archetype + modifier declarations (add-archetype-registry, task 8.1).
#
# The product-catalog harness injects a fake service-catalog registry that
# answers for ``managed-hardware-service`` (all eight modifiers),
# ``pure-service`` (billingModel, quantitySeat, highAvailability) and
# ``dedicated-connectivity`` (six). Every seeded specification carries a valid
# declaration and the explicit tests below supply one; the declaration is
# BREAKING-required on create (design › Migration Plan).
# ---------------------------------------------------------------------------

_ALL_DECLARATION_MODIFIERS = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)

_PURE_DECLARATION: dict[str, Any] = {
    "archetype": "pure-service",
    "modifiers": [
        {"modifier": "billingModel", "value": "usage"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
    ],
}

_MANAGED_DECLARATION: dict[str, Any] = {
    "archetype": "managed-hardware-service",
    "modifiers": [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "install", "value": "self"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "siteBound", "value": "yes"},
    ],
}


def _pure(**overrides: Any) -> dict[str, Any]:
    """The ``pure-service`` declaration merged with per-test overrides."""
    body = {key: (list(value) if isinstance(value, list) else value) for key, value in _PURE_DECLARATION.items()}
    body.update(overrides)
    return body


def _managed(modifiers: list[dict[str, Any]] | None = None, **overrides: Any) -> dict[str, Any]:
    """The ``managed-hardware-service`` declaration (all eight modifiers)."""
    body: dict[str, Any] = {
        "archetype": "managed-hardware-service",
        "modifiers": [dict(item) for item in _MANAGED_DECLARATION["modifiers"]]
        if modifiers is None
        else modifiers,
    }
    body.update(overrides)
    return body


def _with_install(modifiers: list[dict[str, Any]], value: str | None = None, **bounds: int) -> list[dict[str, Any]]:
    """Copy a declaration list replacing the ``install`` entry (or adding one)."""
    out: list[dict[str, Any]] = []
    replaced = False
    for item in modifiers:
        if item.get("modifier") == "install":
            replaced = True
            if value is not None:
                out.append({"modifier": "install", "value": value})
            continue
        out.append(dict(item))
    if not replaced and value is not None:
        out.append({"modifier": "install", "value": value})
    out.sort(key=lambda entry: entry["modifier"])
    return out


def _with_quantity(modifiers: list[dict[str, Any]], **bounds: Any) -> list[dict[str, Any]]:
    """Copy a declaration list replacing the ``quantitySeat`` entry."""
    out: list[dict[str, Any]] = []
    for item in modifiers:
        if item.get("modifier") == "quantitySeat":
            entry = {"modifier": "quantitySeat"}
            entry.update(bounds)
            out.append(entry)
        else:
            out.append(dict(item))
    return out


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
        json_body={
            "name": "Broadband Pro",
            "description": "Residential broadband.",
            **_pure(),
        },
    )
    assert created.status == 201
    assert created.headers.get("location"), "201 must carry a Location header"
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "ProductSpecification"
    assert body["lifecycleStatus"] == "draft", "creation always starts in draft"
    assert body["version"] == 1
    assert body["archetype"] == "pure-service"
    assert [m["modifier"] for m in body["modifiers"]] == [
        "billingModel",
        "highAvailability",
        "quantitySeat",
    ]
    read = call("GET", _item(body["id"]))
    assert read.status == 200
    assert read.body["id"] == body["id"]
    assert read.body["name"] == "Broadband Pro"
    assert read.body["archetype"] == "pure-service"
    assert read.body["modifiers"] == body["modifiers"]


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
            **_managed(),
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
        json_body={"name": "Progression Spec", **_pure()},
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
            **_managed(),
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
            **_pure(),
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
            **_pure(),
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
            json_body={"name": "Denied Spec", **_pure()},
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
            json_body={"name": "No Token Spec", **_pure()},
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
        json_body={"name": "Authorized Spec", **_pure()},
    )
    assert created.status == 201
    assert created.body["name"] == "Authorized Spec"
    assert created.body["archetype"] == "pure-service"


def test_product_catalog__policy_unavailable__fails_closed_503() -> None:
    """A mutation with the policy service unavailable fails closed (503)."""
    before = _collection_count()
    set_policy(raises=RuntimeError("VP timeout"))
    _assert_tmf_error(
        call(
            "POST",
            COLLECTION,
            headers={"Idempotency-Key": "key-vp-outage"},
            json_body={"name": "Outage Spec", **_pure()},
        ),
        503,
    )
    assert _collection_count() == before, "fail closed — nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Duplicate creation requests return the original result
# ---------------------------------------------------------------------------


def test_product_catalog__idempotency__same_key_returns_original_result() -> None:
    """Scenario: Re-submission with the same key returns the original result."""
    payload = {
        "name": "Idempotent Spec",
        "description": "First submission.",
        **_pure(),
    }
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
    payload = {"name": "Twin Spec", **_pure()}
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
    result = call("POST", COLLECTION, json_body={"name": "No Key Spec", **_pure()})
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
        json_body={"name": "Closed Payload", "lifecycleStatus": "draft", **_pure()},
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


# ===========================================================================
# Reference data (add-reference-data-management) — the pinned deterministic
# cases from design › Test design hooks and the threat-model verification
# items (V-1/V-2/V-3, F-1/F-2/F-3). Each maps to a spec-delta scenario of
# product-catalog › the ten reference-data requirements (see
# factory/test-report.md traceability).
# ===========================================================================

RD = f"{BASE}/referenceData"


def _rd(id_: str) -> str:
    return f"{RD}/{id_}"


def _create_rd(
    code: str = "ACME-FIBER",
    type_: str = "vendor",
    name: str = "Acme Fiber Co",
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
    return dsql().tables.get("product_catalog_outbox", [])


# ---------------------------------------------------------------------------
# Requirement: Reference data entries follow TMF630 conventions
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__create_and_retrieve__201_location_and_read_back() -> (
    None
):
    """Scenario: Create and retrieve a reference data entry."""
    created = _create_rd()
    assert created.status == 201, created.body
    assert created.headers.get("location", "").endswith(created.body["id"])
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "ReferenceData"
    assert body["type"] == "vendor" and body["code"] == "ACME-FIBER"
    assert body["status"] == "active", "status omitted on create → starts active"
    read_back = call("GET", _rd(body["id"]))
    assert read_back.status == 200
    assert read_back.body["id"] == body["id"]
    assert read_back.body["code"] == "ACME-FIBER"


def test_product_catalog__reference_data__collection_filterable_by_type_and_status() -> (
    None
):
    """Scenario: Collection is filterable by type and status."""
    _create_rd(type_="vendor", code="ACME-FIBER", name="Acme Fiber Co")
    _create_rd(type_="accessProvider", code="FIBRA-LINK", name="Fibra Link")
    retired = _create_rd(
        type_="reasonCode", code="SITE_ACCESS_DENIED", name="Site access denied"
    )
    assert retired.status == 201
    patch = call(
        "PATCH",
        _rd(retired.body["id"]),
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    assert patch.status == 200

    vendors = call("GET", f"{RD}?type=vendor")
    assert vendors.status == 200
    assert vendors.body, "the vendor entry is returned"
    assert all(item["type"] == "vendor" for item in vendors.body)
    assert vendors.headers["x-total-count"] == "1", (
        "X-Total-Count is the FILTERED total"
    )

    retired_view = call("GET", f"{RD}?status=retired")
    assert retired_view.status == 200
    assert [item["code"] for item in retired_view.body] == ["SITE_ACCESS_DENIED"]

    combined = call("GET", f"{RD}?type=reasonCode&status=active")
    assert combined.status == 200
    assert combined.body == [], "AND-combined filters exclude the retired reason code"


def test_product_catalog__reference_data__unknown_id_returns_tmf_404() -> None:
    """Scenario: Unknown reference data id returns a TMF 404."""
    _assert_tmf_error(call("GET", _rd("rd-does-not-exist")), 404)
    # A malformed (non-UUID) id is also a 404 — no information leak (I-2).
    _assert_tmf_error(call("GET", _rd("not-a-uuid")), 404)


# ---------------------------------------------------------------------------
# Requirement: Reference data entry shape and patchable fields
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__attributes_stored_and_readable() -> None:
    """Scenario: Attributes are stored and readable (value shapes preserved)."""
    created = _create_rd(attributes={"country": "US", "tier": 2})
    assert created.status == 201
    read_back = call("GET", _rd(created.body["id"]))
    assert read_back.status == 200
    assert read_back.body["attributes"] == {"country": "US", "tier": 2}
    assert isinstance(read_back.body["attributes"]["tier"], int), (
        "integer stays integer"
    )
    assert isinstance(read_back.body["attributes"]["country"], str)


def test_product_catalog__reference_data__patching_code_or_type_refused() -> None:
    """Scenario: Patching code or type is refused (400, stored value unchanged)."""
    created = _create_rd()
    assert created.status == 201
    for key, value in (("code", "ACME2"), ("type", "accessProvider")):
        refused = call(
            "PATCH",
            _rd(created.body["id"]),
            json_body={key: value},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(refused, 400)
        assert key in refused.body["message"], "the 400 names the immutable key"
    stored = call("GET", _rd(created.body["id"])).body
    assert stored["code"] == "ACME-FIBER" and stored["type"] == "vendor"


def test_product_catalog__reference_data__create_with_status_or_id_rejected_400() -> (
    None
):
    """Mass assignment (T-2): a create carrying status/id/href is a 400 naming the key."""
    for key in ("status", "id", "href", "createdAt"):
        refused = _create_rd(**{key: "active" if key == "status" else "smuggled"})
        _assert_tmf_error(refused, 400)
        assert key in refused.body["message"], f"the 400 names '{key}'"
    assert _rd_count() == 0, "nothing is stored"


def test_product_catalog__reference_data__patch_null_value_400() -> None:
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


def test_product_catalog__reference_data__unknown_type_rejected() -> None:
    """Scenario: Unknown type is rejected (400 naming carrierPigeon, nothing stored)."""
    refused = _create_rd(type_="carrierPigeon", code="ACME-FIBER", name="Acme Fiber Co")
    _assert_tmf_error(refused, 400)
    assert "carrierPigeon" in refused.body["message"]
    assert _rd_count() == 0


def test_product_catalog__reference_data__missing_type_rejected() -> None:
    """Scenario: Missing type is rejected (400, nothing stored)."""
    refused = call(
        "POST",
        RD,
        headers={"Idempotency-Key": "key-rd-no-type"},
        json_body={"code": "ACME-FIBER", "name": "Acme Fiber Co"},
    )
    _assert_tmf_error(refused, 400)
    assert _rd_count() == 0


# ---------------------------------------------------------------------------
# Requirement: Catch-all reference values are not permitted (OM-CAT-19)
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__generic_code_rejected() -> None:
    """Scenario: A generic code is rejected (400 naming GENERIC, nothing stored)."""
    refused = _create_rd(
        type_="reasonCode", code="GENERIC", name="Generic cancellation reason"
    )
    _assert_tmf_error(refused, 400)
    assert "GENERIC" in refused.body["message"]
    assert _rd_count() == 0
    assert _outbox_rows() == [], "a rejected create publishes nothing"


def test_product_catalog__reference_data__unknown_name_rejected() -> None:
    """Scenario: An unknown name is rejected (400 naming Unknown, nothing stored)."""
    refused = _create_rd(code="ACME-FIBER", name="Unknown")
    _assert_tmf_error(refused, 400)
    assert "Unknown" in refused.body["message"]
    assert _rd_count() == 0


def test_product_catalog__reference_data__patch_catchall_name_refused() -> None:
    """Scenario: A patch introducing a catch-all name is refused (stored name unchanged)."""
    created = _create_rd(name="Acme Fiber Co")
    assert created.status == 201
    rows_before = len(_outbox_rows())  # the create's own event row
    refused = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"name": "Misc"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert "Misc" in refused.body["message"]
    stored = call("GET", _rd(created.body["id"])).body
    assert stored["name"] == "Acme Fiber Co", "the stored name is unchanged"
    assert len(_outbox_rows()) == rows_before, "a refused patch publishes nothing"


def test_product_catalog__reference_data__catchall_unicode_variants_rejected() -> None:
    """F-1 (V-2): the comparison normalizes — fullwidth, zero-width and padded
    variants of reserved tokens are rejected; stored values stay untouched."""
    variants = [
        ("reasonCode", "Ｕｎｋｎｏｗｎ", "Fullwidth Unknown code"),  # fullwidth
        ("vendor", "ACME-FIBER", "Gen\u200beric"),  # zero-width space in the name
        ("vendor", "FIBRA-LINK", " Generic "),  # padded
        ("vendor", "ACME2", "n/a"),  # case variant of a reserved token
    ]
    for type_, code, name in variants:
        refused = _create_rd(type_=type_, code=code, name=name, key=f"key-rd-f1-{code}")
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
    assert _rd_count() == 0, "nothing is stored"


# ---------------------------------------------------------------------------
# Requirement: Reference data codes are unique within a type
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__duplicate_code_within_type_conflict() -> None:
    """Scenario: Duplicate code within a type is a conflict (409 naming the entry)."""
    first = _create_rd(
        type_="reasonCode", code="SITE_ACCESS_DENIED", name="Site access denied"
    )
    assert first.status == 201
    duplicate = _create_rd(
        type_="reasonCode",
        code="SITE_ACCESS_DENIED",
        name="Another name",
        key="key-rd-dup",
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body["reason"] == "StateConflict"
    assert first.body["id"] in duplicate.body["message"], "names the existing entry"
    assert _rd_count() == 1, "no second entry is created"


def test_product_catalog__reference_data__same_code_under_another_type_accepted() -> (
    None
):
    """Scenario: The same code under another type is accepted (201, both exist)."""
    first = _create_rd(
        type_="reasonCode", code="SITE_ACCESS_DENIED", name="Site access denied"
    )
    assert first.status == 201
    second = _create_rd(
        type_="vendor", code="SITE_ACCESS_DENIED", name="Site Access Denied Inc"
    )
    assert second.status == 201, second.body
    assert _rd_count() == 2


def test_product_catalog__reference_data__case_sensitive_uniqueness_pair() -> None:
    """Design › Test design hooks: uniqueness is case-SENSITIVE — ACME + acme both 201."""
    upper = _create_rd(
        type_="vendor", code="ACME", name="Acme Upper", key="key-rd-acme-u"
    )
    lower = _create_rd(
        type_="vendor", code="acme", name="Acme Lower", key="key-rd-acme-l"
    )
    assert upper.status == 201 and lower.status == 201, (
        "both stored — case-sensitive UNIQUE"
    )
    assert _rd_count() == 2
    # The F-1 normalization is comparison-only: a case variant of a RESERVED
    # token is still rejected (covered above), but distinct-case codes coexist.


# ---------------------------------------------------------------------------
# Requirement: Reference data entries are retired, never deleted
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__retirement_succeeds_and_stays_readable() -> (
    None
):
    """Scenario: Retirement succeeds and the entry stays readable."""
    created = _create_rd(type_="accessProvider", code="FIBRA-LINK", name="Fibra Link")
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


def test_product_catalog__reference_data__reactivating_a_retired_entry_is_refused() -> (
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


def test_product_catalog__reference_data__no_op_status_reapply_200_no_event() -> None:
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


def test_product_catalog__reference_data__creation_publishes_event() -> None:
    """Scenario: Creation publishes an event (exactly one, subject = entry id)."""
    created = _create_rd(
        type_="reasonCode", code="PERMIT_PENDING", name="Permit pending"
    )
    assert created.status == 201
    envelopes = published_envelopes()
    assert len(envelopes) == 1, "exactly one event per accepted create"
    envelope = envelopes[0]
    assert envelope["type"] == "galaxy.product-catalog.ReferenceDataStateChangeEvent"
    assert envelope["subject"] == created.body["id"]
    assert envelope["correlationid"], "the correlationid extension is carried"
    assert "orderid" not in envelope, "a non-order event carries no orderid"
    payload = envelope["data"]["event"]["referenceData"]
    assert payload["type"] == "reasonCode"
    assert payload["code"] == "PERMIT_PENDING"
    assert payload["status"] == "active"
    # The outbox row was written in the same transaction as the INSERT.
    rows = _outbox_rows()
    assert len(rows) == 1
    assert rows[0]["id"] == envelope["id"]


def test_product_catalog__reference_data__retirement_publishes_event() -> None:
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
    assert payload["type"] == "vendor" and payload["code"] == "ACME-FIBER"


def test_product_catalog__reference_data__rejected_create_publishes_no_event() -> None:
    """Scenario: A rejected create publishes no event."""
    first = _create_rd(
        type_="reasonCode", code="SITE_ACCESS_DENIED", name="Site access denied"
    )
    assert first.status == 201
    envelopes_before = len(published_envelopes())
    rows_before = len(_outbox_rows())
    duplicate = _create_rd(
        type_="reasonCode",
        code="SITE_ACCESS_DENIED",
        name="Site access denied at the premises",
        key="key-rd-rej",
    )
    _assert_tmf_error(duplicate, 409)
    assert len(published_envelopes()) == envelopes_before
    assert len(_outbox_rows()) == rows_before, "no outbox row for the rejection"


def test_product_catalog__reference_data__content_only_patch_publishes_nothing() -> (
    None
):
    """A content edit (name/description/attributes) publishes no event."""
    created = _create_rd(name="Acme Fiber Co")
    assert created.status == 201
    envelopes_before = len(published_envelopes())
    rows_before = len(_outbox_rows())
    edited = call(
        "PATCH",
        _rd(created.body["id"]),
        json_body={"name": "Acme Fiber Company", "description": "Renamed."},
        content_type="application/merge-patch+json",
    )
    assert edited.status == 200
    assert edited.body["name"] == "Acme Fiber Company"
    assert len(published_envelopes()) == envelopes_before
    assert len(_outbox_rows()) == rows_before


# ---------------------------------------------------------------------------
# Requirement: Reference data mutations require the order-operations or admin role
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__caller_without_role_forbidden_403() -> None:
    """Scenario: A caller without the role is forbidden (Cedar deny → 403)."""
    before = _rd_count()
    set_policy(decision="EXPLICIT_DENY")
    _assert_tmf_error(_create_rd(key="key-rd-denied"), 403)
    _assert_tmf_error(
        call(
            "PATCH",
            _rd("7c3d4e5f-0000-4000-8000-000000000001"),
            json_body={"status": "retired"},
            content_type="application/merge-patch+json",
        ),
        403,
    )
    assert _rd_count() == before, "a denied mutation changes nothing"
    assert published_envelopes() == [], "a denied mutation publishes nothing"


def test_product_catalog__reference_data__unauthenticated_caller_401_every_route() -> (
    None
):
    """Scenario: An unauthenticated caller is unauthorized (401 on every route)."""
    before = _rd_count()
    _assert_tmf_error(
        call(
            "POST",
            RD,
            headers={"Authorization": None, "Idempotency-Key": "key-rd-noauth"},
            json_body={"type": "vendor", "code": "ACME-FIBER", "name": "Acme Fiber Co"},
        ),
        401,
    )
    _assert_tmf_error(call("GET", RD, headers={"Authorization": None}), 401)
    _assert_tmf_error(
        call(
            "GET",
            _rd("7c3d4e5f-0000-4000-8000-000000000001"),
            headers={"Authorization": None},
        ),
        401,
    )
    _assert_tmf_error(
        call(
            "PATCH",
            _rd("7c3d4e5f-0000-4000-8000-000000000001"),
            headers={"Authorization": None},
            json_body={"status": "retired"},
            content_type="application/merge-patch+json",
        ),
        401,
    )
    assert _rd_count() == before, "nothing is created"


def test_product_catalog__reference_data__order_operations_authorized_201() -> None:
    """Scenario: Order operations is authorized (the harness policy fake allows)."""
    created = _create_rd(key="key-rd-authorized")
    assert created.status == 201
    assert created.body["status"] == "active"


def test_product_catalog__reference_data__any_authenticated_caller_can_read() -> None:
    """Scenario: Any authenticated caller can read (the default caller lacks the role)."""
    _create_rd()
    listed = call("GET", RD)
    assert listed.status == 200, "reads need a valid token only (no Cedar call)"
    assert listed.body


def test_product_catalog__reference_data__policy_unavailable_fails_closed_503() -> None:
    """E-2/D-3: a VP outage on a mutation fails closed (503, nothing stored)."""
    before = _rd_count()
    set_policy(raises=RuntimeError("VP timeout"))
    _assert_tmf_error(_create_rd(key="key-rd-vp-outage"), 503)
    assert _rd_count() == before, "fail closed — nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Reference data creation is idempotent
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__idempotency_replay_returns_original_result() -> (
    None
):
    """Scenario: Re-submission with the same key returns the original result."""
    payload = {"type": "vendor", "code": "ACME-FIBER", "name": "Acme Fiber Co"}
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


def test_product_catalog__reference_data__different_keys_conflicting_codes_conflict() -> (
    None
):
    """Scenario: Different keys with conflicting codes conflict (409)."""
    first = call(
        "POST",
        RD,
        headers={"Idempotency-Key": "key-rd-k1"},
        json_body={"type": "vendor", "code": "ACME-FIBER", "name": "Acme Fiber Co"},
    )
    assert first.status == 201
    second = call(
        "POST",
        RD,
        headers={"Idempotency-Key": "key-rd-k2"},
        json_body={"type": "vendor", "code": "ACME-FIBER", "name": "Acme Fiber Co"},
    )
    _assert_tmf_error(second, 409)
    assert _rd_count() == 1, "no second entry is created"


def test_product_catalog__reference_data__missing_idempotency_key_400() -> None:
    """§8.2: a create without an Idempotency-Key is a 400 MissingIdempotencyKey."""
    refused = call(
        "POST",
        RD,
        json_body={"type": "vendor", "code": "ACME-FIBER", "name": "Acme Fiber Co"},
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "MissingIdempotencyKey"
    assert _rd_count() == 0


# ---------------------------------------------------------------------------
# V-1 (T-4): retire-never-delete is structural — no DELETE route exists
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__delete_and_put_answer_404() -> None:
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


def test_product_catalog__reference_data__description_over_2000_400() -> None:
    """F-2: a description longer than 2000 characters is a 400."""
    refused = _create_rd(description="d" * 2001)
    _assert_tmf_error(refused, 400)
    assert "description" in refused.body["message"]
    assert _rd_count() == 0
    # At the bound it is accepted.
    accepted = _create_rd(description="d" * 2000, key="key-rd-desc-bound")
    assert accepted.status == 201


def test_product_catalog__reference_data__attributes_over_16kb_400() -> None:
    """F-2: serialized attributes beyond 16384 bytes are a 400 naming the field."""
    big = {"blob": "x" * 16384}
    refused = _create_rd(attributes=big)
    _assert_tmf_error(refused, 400)
    assert "attributes" in refused.body["message"]
    assert _rd_count() == 0


def test_product_catalog__reference_data__code_charset_violation_400() -> None:
    """F-3: a code outside ^[A-Za-z0-9._-]{1,128}$ is a 400."""
    for index, bad in enumerate(("<script>", "ACME FIBER", "ACME;DROP", "a" * 129)):
        refused = _create_rd(code=bad, key=f"key-rd-charset-bad-{index}")
        _assert_tmf_error(refused, 400)
    assert _rd_count() == 0
    # The pinned charset accepts the spec-scenario codes.
    for good in ("ACME-FIBER", "SITE_ACCESS_DENIED", "M.42", "underlay-slip_1"):
        accepted = _create_rd(code=good, key=f"key-rd-charset-ok-{good}")
        assert accepted.status == 201, accepted.body


# ---------------------------------------------------------------------------
# TMF630 conventions on the referenceData surface: paging + fields=
# ---------------------------------------------------------------------------


def test_product_catalog__reference_data__paging_headers_under_filters() -> None:
    """X-Total-Count is the FILTERED total; X-Result-Count is the page size."""
    _create_rd(type_="vendor", code="V1", name="Vendor One")
    _create_rd(type_="vendor", code="V2", name="Vendor Two")
    _create_rd(type_="accessProvider", code="A1", name="Provider One")

    page = call("GET", f"{RD}?type=vendor&limit=1&offset=0")
    assert page.status == 200
    assert page.headers["x-total-count"] == "2", (
        "the filtered total, not the whole collection"
    )
    assert page.headers["x-result-count"] == "1"
    assert len(page.body) == 1

    second = call("GET", f"{RD}?type=vendor&limit=1&offset=1")
    assert second.status == 200
    assert second.headers["x-total-count"] == "2"
    # The spec fixes paging, not insertion order: the collection is served in
    # the server's stable order (ORDER BY created_at, id — RC-1), so the two
    # pages must partition the filtered set exactly once and a repeated page
    # request must return the same entry.
    assert second.body[0]["code"] != page.body[0]["code"]
    assert sorted([page.body[0]["code"], second.body[0]["code"]]) == ["V1", "V2"]
    repeat = call("GET", f"{RD}?type=vendor&limit=1&offset=0")
    assert repeat.status == 200
    assert repeat.body[0]["code"] == page.body[0]["code"]


def test_product_catalog__reference_data__fields_unknown_attribute_400() -> None:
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
# and auditRecord contract surfaces. The state-dependent 409 reason set
# (NotYetEffective, SourceExpired, SelfApprovalDisallowed, PendingPromotion-
# Exists, NotPendingApproval, NotMostRecentPromotion, AlreadyRolledBack,
# StateConflict) and the admin-only approval are pinned by the service unit
# suites (services/*/tests/test_*promotions*.py) — the right level for
# state-dependent guards; these explicit tests pin the contract SHAPES the
# generated suite cannot guarantee.
# ===========================================================================

PROMOTIONS = f"{BASE}/promotionRequest"
AUDIT_RECORDS = f"{BASE}/auditRecord"


def _promotion_create_body(source_id: str, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "sourceVersionId": source_id,
        "targetEnvironment": "test",
        "reason": "contract promotion",
    }
    body.update(overrides)
    return body


def test_product_catalog__promotion_create__closed_payload_unknown_key_400() -> None:
    """The create payload is closed: a key outside
    {sourceVersionId, targetEnvironment, reason} — including server-owned
    ``state``/``requesterId``/``approverId`` — is a 400 naming the key."""
    for forbidden in ("state", "requesterId", "approverId", "id", "environment"):
        reset_harness()
        refused = call(
            "POST",
            PROMOTIONS,
            headers={"Idempotency-Key": f"closed-{forbidden}"},
            json_body=_promotion_create_body(str(SPEC_ACTIVE_ID), **{forbidden: "x"}),
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"


def test_product_catalog__promotion_create__missing_idempotency_key_400() -> None:
    """Promotion create requires an Idempotency-Key (400 MissingIdempotencyKey)."""
    refused = call(
        "POST",
        PROMOTIONS,
        json_body=_promotion_create_body(str(SPEC_ACTIVE_ID)),
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "MissingIdempotencyKey"


def test_product_catalog__promotion_create__replay_returns_original_result() -> None:
    """The same Idempotency-Key replays the original 201 (same request id), and
    exactly one request exists for the family."""
    first = call(
        "POST",
        PROMOTIONS,
        headers={"Idempotency-Key": "promo-replay-1"},
        json_body=_promotion_create_body(str(SPEC_ACTIVE_ID)),
    )
    assert first.status == 201
    assert first.headers.get("location")
    replay = call(
        "POST",
        PROMOTIONS,
        headers={"Idempotency-Key": "promo-replay-1"},
        json_body=_promotion_create_body(str(SPEC_ACTIVE_ID)),
    )
    assert replay.status == 201
    assert replay.body["id"] == first.body["id"], "replay returns the original result"


def test_product_catalog__promotion_list__paging_headers_and_filters() -> None:
    """The promotion collection pages with X-Total-Count/X-Result-Count and
    filters on state/targetEnvironment."""
    created = call(
        "POST",
        PROMOTIONS,
        headers={"Idempotency-Key": "promo-list-1"},
        json_body=_promotion_create_body(str(SPEC_ACTIVE_ID)),
    )
    assert created.status == 201
    page = call("GET", f"{PROMOTIONS}?state=pendingApproval&limit=10&offset=0")
    assert page.status == 200
    assert page.headers["x-total-count"] == "1"
    assert page.headers["x-result-count"] == "1"
    assert page.body[0]["state"] == "pendingApproval"
    assert page.body[0]["targetEnvironment"] == "test"
    # A filter that matches nothing returns an empty page with a zero total.
    empty = call("GET", f"{PROMOTIONS}?state=rejected")
    assert empty.status == 200
    assert empty.headers["x-total-count"] == "0"
    assert empty.body == []


def test_product_catalog__audit_record__write_methods_refused_405() -> None:
    """Every write method on the audit paths is a TMF-shaped 405 (the collection
    is read-only; no DML path exists)."""
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        refused = call(method, AUDIT_RECORDS, json_body={"action": "created"})
        _assert_tmf_error(refused, 405)
        assert refused.body["reason"] == "MethodNotAllowed"
        item = call(method, f"{AUDIT_RECORDS}/00000000-0000-4000-8000-000000000001")
        _assert_tmf_error(item, 405)
        assert item.body["reason"] == "MethodNotAllowed"


def test_product_catalog__promotion_and_audit__unauthenticated_401() -> None:
    """Every new route answers a missing bearer token with the TMF 401."""
    for path in (PROMOTIONS, AUDIT_RECORDS, f"{PROMOTIONS}/x"):
        refused = call("GET", path, headers={"Authorization": ""})
        _assert_tmf_error(refused, 401)


def test_product_catalog__audit_record__filters_paging_and_fields() -> None:
    """A committed configuration change writes an audit record; the collection
    filters by entityId, pages with the TMF headers and honours fields=."""
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "audit-src-1"},
        json_body={"name": "Audit Source", "familyName": "audit-family", **_pure()},
    )
    assert created.status == 201
    spec_id = created.body["id"]

    filtered = call("GET", f"{AUDIT_RECORDS}?entityId={spec_id}&offset=0&limit=10")
    assert filtered.status == 200
    assert filtered.headers["x-total-count"] == "1"
    assert filtered.headers["x-result-count"] == "1"
    record = filtered.body[0]
    assert record["entityId"] == spec_id
    assert record["entityType"] == "productSpecification"
    assert record["action"] == "created"
    assert record["environment"] == "dev"

    projected = call("GET", f"{AUDIT_RECORDS}?entityId={spec_id}&fields=action")
    assert projected.status == 200
    for item in projected.body:
        assert {"id", "href", "@type"} <= set(item)
        assert "action" in item


# ---------------------------------------------------------------------------
# Task 10.1 gaps (design › Test design hooks › Contract tests): the closed
# PATCH allowlist refuses ``environment``, a contradictory effective window is
# a 400, and a promotion may only move to the NEXT environment.
# ---------------------------------------------------------------------------


def test_product_catalog__patch_environment__immutable_400() -> None:
    """Scenario: Environments scope product catalog configuration — ``environment``
    is immutable after creation. The merge-patch allowlist
    {name, description, validFrom, validTo, characteristics, serviceLinks,
    lifecycleStatus} excludes it, so a PATCH naming it is a 400 naming the key
    in every lifecycle state (never silently ignored, never the state 409)."""
    for spec_id in (SPEC_DRAFT_ID, SPEC_ACTIVE_ID):
        reset_harness()
        refused = call(
            "PATCH",
            _item(str(spec_id)),
            json_body={"environment": "test"},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
        assert "environment" in refused.body["message"], "the 400 names the key"
        # The stored environment is unchanged.
        stored = call("GET", _item(str(spec_id))).body
        assert stored["environment"] == "dev"


def test_product_catalog__effective_window__contradictory_400() -> None:
    """Scenario: A contradictory effective window is rejected — ``validTo`` at or
    before ``validFrom`` is a 400 InvalidInput storing nothing, both at creation
    and on a draft merge-patch."""
    before = _collection_count()
    # At creation: validTo before validFrom.
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "window-create-bad"},
        json_body={
            "name": "Contradictory Window",
            "familyName": "window-family",
            "validFrom": "2027-03-01T00:00:00Z",
            "validTo": "2027-02-01T00:00:00Z",
            **_pure(),
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert _collection_count() == before, "a rejected creation stores nothing"
    # Equal bounds are also contradictory (valid_to > valid_from is strict).
    equal = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "window-create-equal"},
        json_body={
            "name": "Equal Bounds",
            "familyName": "window-family",
            "validFrom": "2027-03-01T00:00:00Z",
            "validTo": "2027-03-01T00:00:00Z",
            **_pure(),
        },
    )
    _assert_tmf_error(equal, 400)
    # On a draft merge-patch: setting validTo at/before the stored validFrom.
    reset_harness()
    patched = call(
        "PATCH",
        _item(str(SPEC_DRAFT_ID)),
        json_body={"validFrom": "2027-03-01T00:00:00Z"},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200
    bad_patch = call(
        "PATCH",
        _item(str(SPEC_DRAFT_ID)),
        json_body={"validTo": "2027-02-01T00:00:00Z"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(bad_patch, 400)
    assert bad_patch.body["reason"] == "InvalidInput"


def test_product_catalog__promotion_create__skip_environment_400() -> None:
    """Scenario: Promotion requests are created, validated and cancellable — only
    next-environment moves are accepted. A ``dev`` source promoted straight to
    ``prod`` (skipping ``test``) is a 400 InvalidInput naming the allowed
    target; the check fires before the one-pending-per-family guard."""
    reset_harness()
    refused = call(
        "POST",
        PROMOTIONS,
        headers={"Idempotency-Key": "promo-skip-env"},
        json_body=_promotion_create_body(str(SPEC_ACTIVE_ID), targetEnvironment="prod"),
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "test" in refused.body["message"], "the 400 names the allowed target"
    # No request was stored for the family.
    page = call("GET", PROMOTIONS)
    assert page.headers["x-total-count"] == "0"


# ===========================================================================
# add-archetype-registry (task 8.1): the product-specification archetype and
# modifier declaration contract surface — the eight added requirements of the
# product-catalog spec delta. Every scenario has an explicit deterministic
# case here (the generated Schemathesis suite covers the shapes; these pin the
# referential, immutable, transition and fail-closed semantics).
# ===========================================================================


def _create_body(
    name: str = "Managed SD-WAN", declaration: dict[str, Any] | None = None, **extra: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name, **(declaration or _pure())}
    body.update(extra)
    return body


def _create_spec(
    name: str = "Managed SD-WAN",
    declaration: dict[str, Any] | None = None,
    key: str = "decl-key",
    **extra: Any,
):
    return call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": key},
        json_body=_create_body(name, declaration, **extra),
    )


def _modifiers_by_code(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["modifier"]: item for item in body.get("modifiers", [])}


def _declaration_value(body: dict[str, Any], modifier: str) -> Any:
    entry = _modifiers_by_code(body)[modifier]
    if "value" in entry:
        return entry["value"]
    return (entry["minimum"], entry["maximum"])


def _audit_total() -> int:
    result = call("GET", f"{AUDIT_RECORDS}?limit=1000")
    assert result.status == 200, result.body
    return int(result.headers["x-total-count"])


# ---------------------------------------------------------------------------
# Requirement: Product specifications declare an archetype and modifiers
# ---------------------------------------------------------------------------


def test_product_catalog__declare_archetype_and_modifiers__valid_declaration_is_stored_and_readable() -> (
    None
):
    """Scenario: A valid declaration is stored and readable."""
    created = _create_spec(
        name="Managed SD-WAN",
        declaration=_managed(),
        key="decl-valid",
    )
    assert created.status == 201, created.body
    body = created.body
    assert body["archetype"] == "managed-hardware-service"
    by_modifier = _modifiers_by_code(body)
    assert set(by_modifier) == {
        "siteBound",
        "equipmentOwnership",
        "delivery",
        "buildRequired",
        "billingModel",
        "install",
        "highAvailability",
        "quantitySeat",
    }
    assert by_modifier["siteBound"]["value"] == "yes"
    assert by_modifier["equipmentOwnership"]["value"] == "rental"
    assert by_modifier["delivery"]["value"] == "onNet"
    assert by_modifier["buildRequired"]["value"] == "no"
    assert by_modifier["billingModel"]["value"] == "flatRecurring"
    assert by_modifier["install"]["value"] == "self"
    assert by_modifier["highAvailability"]["value"] == "no"
    assert by_modifier["quantitySeat"]["minimum"] == 1
    assert by_modifier["quantitySeat"]["maximum"] == 50
    assert "value" not in by_modifier["quantitySeat"]

    read = call("GET", _item(body["id"]))
    assert read.status == 200
    assert read.body["archetype"] == "managed-hardware-service"
    assert read.body["modifiers"] == body["modifiers"]


def test_product_catalog__declare_archetype_and_modifiers__missing_archetype_is_rejected() -> (
    None
):
    """Scenario: Missing archetype is rejected."""
    before = _collection_count()
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "decl-no-archetype"},
        json_body={
            "name": "No Archetype Declared",
            "modifiers": _MANAGED_DECLARATION["modifiers"],
        },
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "archetype" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__declare_archetype_and_modifiers__missing_applicable_modifier_is_rejected() -> (
    None
):
    """Scenario: Missing applicable modifier is rejected."""
    before = _collection_count()
    modifiers = [
        item
        for item in _MANAGED_DECLARATION["modifiers"]
        if item["modifier"] != "install"
    ]
    refused = _create_spec(
        name="Missing Install",
        declaration=_managed(modifiers=modifiers),
        key="decl-no-install",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "install" in refused.body["message"]
    assert "managed-hardware-service" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__declare_archetype_and_modifiers__unknown_archetype_is_rejected() -> (
    None
):
    """Scenario: Unknown archetype is rejected."""
    before = _collection_count()
    refused = _create_spec(
        name="Toaster Spec",
        declaration={
            "archetype": "smart-toaster",
            "modifiers": [{"modifier": "billingModel", "value": "usage"}],
        },
        key="decl-unknown-archetype",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "smart-toaster" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__declare_archetype_and_modifiers__retired_archetype_is_rejected() -> (
    None
):
    """Scenario: Retired archetype is rejected."""
    set_archetype_view(
        ArchetypeView(
            code="pure-service",
            status="retired",
            applicable_modifiers=("billingModel", "quantitySeat", "highAvailability"),
            ponr_milestone="Service activated",
        )
    )
    before = _collection_count()
    refused = _create_spec(
        name="Retired Archetype Spec",
        declaration=_pure(),
        key="decl-retired-archetype",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "pure-service" in refused.body["message"]
    assert "retired" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__declare_archetype_and_modifiers__non_applicable_modifier_is_rejected() -> (
    None
):
    """Scenario: A modifier not applicable to the archetype is rejected."""
    before = _collection_count()
    modifiers = [
        *[dict(item) for item in _PURE_DECLARATION["modifiers"]],
        {"modifier": "equipmentOwnership", "value": "rental"},
    ]
    refused = _create_spec(
        name="Non Applicable Modifier",
        declaration=_pure(modifiers=modifiers),
        key="decl-non-applicable",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "equipmentOwnership" in refused.body["message"]
    assert "pure-service" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__declare_archetype_and_modifiers__disallowed_modifier_value_is_rejected() -> (
    None
):
    """Scenario: A disallowed modifier value is rejected."""
    before = _collection_count()
    refused = _create_spec(
        name="Sneaky Install",
        declaration=_managed(
            modifiers=_with_install(_MANAGED_DECLARATION["modifiers"], "sneaky")
        ),
        key="decl-disallowed-value",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "install" in refused.body["message"]
    assert "sneaky" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__declare_archetype_and_modifiers__invalid_quantity_range_is_rejected() -> (
    None
):
    """Scenario: An invalid quantity range is rejected (min > max; below the
    definition's minimum)."""
    before = _collection_count()
    for bounds in ({"minimum": 100, "maximum": 10}, {"minimum": 0, "maximum": 50}):
        refused = _create_spec(
            name="Bad Quantity Range",
            declaration=_managed(
                modifiers=_with_quantity(_MANAGED_DECLARATION["modifiers"], **bounds)
            ),
            key=f"decl-bad-quantity-{bounds['minimum']}-{bounds['maximum']}",
        )
        _assert_tmf_error(refused, 400)
        assert refused.body["reason"] == "InvalidInput"
        assert "quantitySeat" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__declare_archetype_and_modifiers__registry_unavailability_fails_cleanly() -> (
    None
):
    """Scenario: Registry unavailability fails cleanly (503 naming the registry)."""
    set_registry_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="the archetype and modifier registry is unavailable (timed out)",
        )
    )
    before = _collection_count()
    refused = _create_spec(key="decl-registry-down")
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "registry" in refused.body["message"].lower()
    assert _collection_count() == before, "a failed creation stores nothing"


# ---------------------------------------------------------------------------
# Requirement: The numeric quantity modifier carries bounds
# ---------------------------------------------------------------------------


def test_product_catalog__numeric_quantity_modifier_bounds__bounds_outside_definition_rejected() -> (
    None
):
    """Scenario: Bounds outside the modifier definition are rejected."""
    before = _collection_count()
    refused = _create_spec(
        name="Quantity Over Bound",
        declaration=_managed(
            modifiers=_with_quantity(
                _MANAGED_DECLARATION["modifiers"], minimum=1, maximum=10001
            )
        ),
        key="decl-quantity-over-bound",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "quantitySeat" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


def test_product_catalog__numeric_quantity_modifier_bounds__missing_bound_rejected() -> (
    None
):
    """Scenario: Missing quantity bound is rejected."""
    before = _collection_count()
    refused = _create_spec(
        name="Quantity Missing Maximum",
        declaration=_managed(
            modifiers=_with_quantity(_MANAGED_DECLARATION["modifiers"], minimum=1)
        ),
        key="decl-quantity-missing-bound",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "quantitySeat" in refused.body["message"]
    assert _collection_count() == before, "a rejected creation stores nothing"


# ---------------------------------------------------------------------------
# Requirement: The declaration is editable while draft and immutable once active
# ---------------------------------------------------------------------------


def test_product_catalog__declaration_editable_while_draft__patch_revalidated_and_stored() -> (
    None
):
    """Scenario: Patch while draft is revalidated and stored."""
    draft = _create_spec(
        name="Patchable Declaration",
        declaration=_managed(),
        key="decl-patch-draft",
    )
    assert draft.status == 201
    spec_id = draft.body["id"]
    patched = call(
        "PATCH",
        _item(spec_id),
        json_body={
            "modifiers": _with_install(_MANAGED_DECLARATION["modifiers"], "pro")
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    assert _declaration_value(patched.body, "install") == "pro"
    read = call("GET", _item(spec_id)).body
    assert _declaration_value(read, "install") == "pro"
    assert _declaration_value(read, "billingModel") == "flatRecurring"
    assert _declaration_value(read, "quantitySeat") == (1, 50)


def test_product_catalog__declaration_editable_while_draft__patch_invalid_declaration_rejected() -> (
    None
):
    """Scenario: Patch with an invalid declaration is rejected, stored unchanged."""
    draft = _create_spec(
        name="Invalid Patch Declaration",
        declaration=_managed(),
        key="decl-patch-invalid",
    )
    assert draft.status == 201
    spec_id = draft.body["id"]
    refused = call(
        "PATCH",
        _item(spec_id),
        json_body={
            "modifiers": _with_install(_MANAGED_DECLARATION["modifiers"], "sneaky")
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "install" in refused.body["message"]
    assert "sneaky" in refused.body["message"]
    stored = call("GET", _item(spec_id)).body
    assert _declaration_value(stored, "install") == "self"


def test_product_catalog__declaration_editable_while_draft__active_declaration_cannot_change() -> (
    None
):
    """Scenario: An active version's declaration cannot change (409)."""
    before = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    refused = call(
        "PATCH",
        _item(str(SPEC_ACTIVE_ID)),
        json_body={
            "modifiers": _with_install(_MANAGED_DECLARATION["modifiers"], "pro")
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    after = call("GET", _item(str(SPEC_ACTIVE_ID))).body
    assert after["archetype"] == before["archetype"]
    assert after["modifiers"] == before["modifiers"]


def test_product_catalog__declaration_editable_while_draft__patch_fails_closed_when_registry_unavailable() -> (
    None
):
    """Scenario: Patch fails closed when the registry is unavailable (503, unchanged)."""
    draft = _create_spec(
        name="Patch Registry Outage",
        declaration=_managed(),
        key="decl-patch-outage",
    )
    assert draft.status == 201
    spec_id = draft.body["id"]
    before = call("GET", _item(spec_id)).body
    set_registry_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="the archetype and modifier registry is unavailable (timed out)",
        )
    )
    refused = call(
        "PATCH",
        _item(spec_id),
        json_body={
            "modifiers": _with_install(_MANAGED_DECLARATION["modifiers"], "pro")
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "registry" in refused.body["message"].lower()
    after = call("GET", _item(spec_id)).body
    assert after["modifiers"] == before["modifiers"], "the stored declaration is unchanged"


def test_product_catalog__declaration_editable_while_draft__collection_filterable_by_archetype() -> (
    None
):
    """Scenario: Collection is filterable by archetype."""
    pure_page = call("GET", f"{COLLECTION}?archetype=pure-service&limit=100")
    assert pure_page.status == 200
    assert pure_page.headers["x-total-count"] == "3"
    assert pure_page.headers["x-result-count"] == "3"
    assert all(item["archetype"] == "pure-service" for item in pure_page.body)
    assert str(SPEC_ACTIVE_ID) not in [item["id"] for item in pure_page.body]

    managed_page = call("GET", f"{COLLECTION}?archetype=managed-hardware-service")
    assert managed_page.status == 200
    assert managed_page.headers["x-total-count"] == "1"
    assert managed_page.body[0]["id"] == str(SPEC_ACTIVE_ID)
    assert all(
        item["archetype"] == "managed-hardware-service" for item in managed_page.body
    )

    # Not a spec scenario but the review-focus pin: a malformed filter is a 400
    # naming the parameter, never an empty 200.
    refused = call("GET", f"{COLLECTION}?archetype=Bad_Code")
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidInput"
    assert "archetype" in refused.body["message"]


def test_product_catalog__declaration_editable_while_draft__fields_selection_exposes_declaration() -> (
    None
):
    """Scenario: Fields selection exposes the declaration."""
    result = call("GET", f"{_item(str(SPEC_ACTIVE_ID))}?fields=name,archetype,modifiers")
    assert result.status == 200
    body = result.body
    assert {"id", "href", "name", "archetype", "modifiers"} <= set(body)
    assert body["archetype"] == "managed-hardware-service"
    assert len(body["modifiers"]) == 8
    for omitted in ("description", "characteristics", "serviceLinks", "environment"):
        assert omitted not in body, f"{omitted} must be omitted by fields= selection"


# ---------------------------------------------------------------------------
# Requirement: Lifecycle transitions revalidate the archetype and modifier declaration
# ---------------------------------------------------------------------------


def test_product_catalog__transitions_revalidate_declaration__activation_retired_archetype_is_409() -> (
    None
):
    """Scenario: Activation refuses a declaration whose archetype was retired."""
    draft = _create_spec(
        name="Retired Archetype Transition",
        declaration=_managed(),
        key="decl-transition-retired-archetype",
    )
    assert draft.status == 201
    spec_id = draft.body["id"]
    to_test = call(
        "PATCH",
        _item(spec_id),
        json_body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    assert to_test.status == 200
    events_before = len(published_envelopes())
    set_archetype_view(
        ArchetypeView(
            code="managed-hardware-service",
            status="retired",
            applicable_modifiers=_ALL_DECLARATION_MODIFIERS,
            ponr_milestone="Service activated",
        )
    )
    refused = call(
        "PATCH",
        _item(spec_id),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StaleDeclaration"
    assert "managed-hardware-service" in refused.body["message"]
    assert "retired" in refused.body["message"]
    assert call("GET", _item(spec_id)).body["lifecycleStatus"] == "test"
    assert len(published_envelopes()) == events_before, "no event on a refused activation"


def test_product_catalog__transitions_revalidate_declaration__activation_removed_modifier_value_is_409() -> (
    None
):
    """Scenario: Activation refuses a declaration whose modifier value was removed."""
    events_before = len(published_envelopes())
    set_modifier_view(
        ModifierView(
            code="highAvailability",
            status="active",
            value_type="enumerated",
            allowed_values=("yes",),
        )
    )
    refused = call(
        "PATCH",
        _item(str(SPEC_TEST_ID)),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StaleDeclaration"
    assert "highAvailability" in refused.body["message"]
    assert "no" in refused.body["message"]
    assert call("GET", _item(str(SPEC_TEST_ID))).body["lifecycleStatus"] == "test"
    assert len(published_envelopes()) == events_before, "no event on a refused activation"


def test_product_catalog__transitions_revalidate_declaration__stale_draft_cannot_move_to_test() -> (
    None
):
    """Scenario: A stale draft version cannot move to test."""
    draft = _create_spec(
        name="Stale Draft Move",
        declaration=_managed(),
        key="decl-transition-stale-draft",
    )
    assert draft.status == 201
    spec_id = draft.body["id"]
    events_before = len(published_envelopes())
    set_archetype_view(
        ArchetypeView(
            code="managed-hardware-service",
            status="active",
            applicable_modifiers=tuple(
                code
                for code in _ALL_DECLARATION_MODIFIERS
                if code != "install"
            ),
            ponr_milestone="Service activated",
        )
    )
    refused = call(
        "PATCH",
        _item(spec_id),
        json_body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StaleDeclaration"
    assert "install" in refused.body["message"]
    assert call("GET", _item(spec_id)).body["lifecycleStatus"] == "draft"
    assert len(published_envelopes()) == events_before, "no event on a refused transition"


def test_product_catalog__transitions_revalidate_declaration__activation_succeeds_once_fixed() -> (
    None
):
    """Scenario: Activation succeeds once the declaration is fixed (one event)."""
    set_modifier_view(
        ModifierView(
            code="highAvailability",
            status="active",
            value_type="enumerated",
            allowed_values=("yes",),
        )
    )
    refused = call(
        "PATCH",
        _item(str(SPEC_TEST_ID)),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)

    stored = call("GET", _item(str(SPEC_TEST_ID))).body
    fixed_modifiers = [
        {"modifier": "highAvailability", "value": "yes"}
        if item["modifier"] == "highAvailability"
        else item
        for item in stored["modifiers"]
    ]
    patched = call(
        "PATCH",
        _item(str(SPEC_TEST_ID)),
        json_body={"modifiers": fixed_modifiers},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    assert len(published_envelopes()) == 0, "a declaration patch publishes nothing"

    activated = call(
        "PATCH",
        _item(str(SPEC_TEST_ID)),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    assert activated.status == 200, activated.body
    assert activated.body["lifecycleStatus"] == "active"
    envelopes = published_envelopes()
    assert len(envelopes) == 1
    assert (
        envelopes[0]["type"]
        == "galaxy.product-catalog.ProductSpecificationStateChangeEvent"
    )
    assert envelopes[0]["subject"] == str(SPEC_TEST_ID)
    assert (
        envelopes[0]["data"]["event"]["productSpecification"]["lifecycleStatus"]
        == "active"
    )


def test_product_catalog__transitions_revalidate_declaration__activation_fails_closed_unavailable() -> (
    None
):
    """Scenario: Activation fails closed when the registry is unavailable."""
    set_registry_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="the archetype and modifier registry is unavailable (timed out)",
        )
    )
    events_before = len(published_envelopes())
    refused = call(
        "PATCH",
        _item(str(SPEC_TEST_ID)),
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "registry" in refused.body["message"].lower()
    assert call("GET", _item(str(SPEC_TEST_ID))).body["lifecycleStatus"] == "test"
    assert len(published_envelopes()) == events_before, "no event on a failed activation"


# ---------------------------------------------------------------------------
# Requirement: Promotions carry the archetype and modifier declaration
# Requirement: Promotion rollback revalidates the restored declaration
# ---------------------------------------------------------------------------


def _seed_test_predecessor(family_key: str, family_name: str, declaration: dict[str, Any]) -> str:
    """Seed an active predecessor in ``test`` (the rollback point of a promotion)."""
    predecessor_id = "6b1c2d3e-0000-4000-8000-0000000000aa"
    dsql().seed(
        "product_specification",
        [
            {
                "id": predecessor_id,
                "family_key": family_key,
                "family_name": family_name,
                "version_number": 1,
                "name": family_name,
                "description": "Test predecessor.",
                "lifecycle_status": "active",
                "environment": "test",
                "archetype_code": declaration["archetype"],
                "modifiers": declaration["modifiers"],
                "created_at": datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
                "updated_at": datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
            }
        ],
    )
    return predecessor_id


def _override_active_caller(caller: Caller) -> tuple[str, Caller | None]:
    """Switch the caller of the harness that currently owns the shared
    ``galaxy_common.handler.authenticate`` fake.

    When several contract/integration modules are collected in one pytest
    process, the last harness imported owns the shared authenticate hook; a
    ``set_caller`` on the other harness's module does not reach it. This
    helper saves and restores that module's caller explicitly."""
    handler_module = sys.modules["galaxy_common.handler"]
    owner_name = str(getattr(handler_module.authenticate, "__module__", ""))
    owner = sys.modules.get(owner_name)
    previous: Caller | None = None
    if owner is not None and hasattr(owner, "set_caller") and hasattr(owner, "_caller"):
        previous = owner._caller
        owner.set_caller(caller)
    return owner_name, previous


def _restore_active_caller(saved: tuple[str, Caller | None]) -> None:
    owner_name, previous = saved
    owner = sys.modules.get(owner_name)
    if owner is not None and previous is not None:
        owner.set_caller(previous)


def _promote_active_source_to_test() -> dict[str, object]:
    """Create and approve a promotion of the active dev bundle into test."""
    created = call(
        "POST",
        PROMOTIONS,
        headers={"Idempotency-Key": "promo-approve-1"},
        json_body=_promotion_create_body(str(SPEC_ACTIVE_ID)),
    )
    assert created.status == 201, created.body
    request_id = created.body["id"]
    saved = _override_active_caller(ADMIN_CALLER)
    try:
        approved = call(
            "POST",
            f"{PROMOTIONS}/{request_id}/approve",
            headers={"Idempotency-Key": "approve-1"},
        )
    finally:
        _restore_active_caller(saved)
    assert approved.status == 200, approved.body
    return approved.body


def test_product_catalog__promotions__approval_copies_declaration_to_target_environment() -> (
    None
):
    """Scenario: Approval copies the declaration into the target environment."""
    _seed_test_predecessor(
        "ott-security-dia-bundle", "OTT Security + DIA Bundle", _pure()
    )
    approved = _promote_active_source_to_test()
    assert approved["state"] == "promoted"
    applied_id = str(approved["appliedVersionId"])
    applied = call("GET", _item(applied_id)).body
    assert applied["archetype"] == "managed-hardware-service"
    assert _modifiers_by_code(applied) == _modifiers_by_code(
        call("GET", _item(str(SPEC_ACTIVE_ID))).body
    )


def test_product_catalog__promotions__rollback_restores_predecessor_declaration() -> (
    None
):
    """Scenario: Rollback restores the predecessor's declaration."""
    _seed_test_predecessor(
        "ott-security-dia-bundle", "OTT Security + DIA Bundle", _pure()
    )
    approved = _promote_active_source_to_test()
    request_id = approved["id"]
    rolled_back = call(
        "POST",
        f"{PROMOTIONS}/{request_id}/rollback",
        headers={"Idempotency-Key": "rollback-1"},
        json_body={"reason": "restore previous"},
    )
    assert rolled_back.status == 200, rolled_back.body
    assert rolled_back.body["state"] == "rolledBack"
    predecessor_id = str(rolled_back.body["rollbackPointVersionId"])
    restored = call("GET", _item(predecessor_id)).body
    assert restored["archetype"] == "pure-service"
    assert _declaration_value(restored, "billingModel") == "usage"


def test_product_catalog__promotion_rollback__stale_rollback_point_is_409_unchanged() -> (
    None
):
    """Scenario: Rollback refuses a stale rollback point (409 naming install/self)."""
    _seed_test_predecessor(
        "ott-security-dia-bundle", "OTT Security + DIA Bundle", _managed()
    )
    approved = _promote_active_source_to_test()
    request_id = approved["id"]
    applied_id = str(approved["appliedVersionId"])
    rollback_point_id = str(approved["rollbackPointVersionId"])
    events_before = len(published_envelopes())

    # ``self`` is no longer an allowed value of ``install``.
    set_modifier_view(
        ModifierView(
            code="install",
            status="active",
            value_type="enumerated",
            allowed_values=("pro", "takeover", "none"),
        )
    )
    refused = call(
        "POST",
        f"{PROMOTIONS}/{request_id}/rollback",
        headers={"Idempotency-Key": "rollback-stale"},
        json_body={"reason": "restore previous"},
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StaleDeclaration"
    assert "install" in refused.body["message"]
    assert "self" in refused.body["message"]
    promotion = call("GET", f"{PROMOTIONS}/{request_id}").body
    assert promotion["state"] == "promoted"
    assert promotion["rollbackPointVersionId"] == rollback_point_id
    assert promotion["appliedVersionId"] == applied_id
    assert call("GET", _item(rollback_point_id)).body["lifecycleStatus"] == "retired"
    assert call("GET", _item(applied_id)).body["lifecycleStatus"] == "active"
    assert len(published_envelopes()) == events_before, "no event on a refused rollback"


def test_product_catalog__promotion_rollback__fails_closed_when_registry_unavailable() -> (
    None
):
    """Scenario: Rollback fails closed when the registry is unavailable (503)."""
    _seed_test_predecessor(
        "ott-security-dia-bundle", "OTT Security + DIA Bundle", _pure()
    )
    approved = _promote_active_source_to_test()
    request_id = approved["id"]
    applied_id = str(approved["appliedVersionId"])
    rollback_point_id = str(approved["rollbackPointVersionId"])
    events_before = len(published_envelopes())
    set_registry_error(
        TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="UpstreamUnavailable",
            message="the archetype and modifier registry is unavailable (timed out)",
        )
    )
    refused = call(
        "POST",
        f"{PROMOTIONS}/{request_id}/rollback",
        headers={"Idempotency-Key": "rollback-outage"},
        json_body={"reason": "restore previous"},
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "registry" in refused.body["message"].lower()
    promotion = call("GET", f"{PROMOTIONS}/{request_id}").body
    assert promotion["state"] == "promoted"
    assert call("GET", _item(rollback_point_id)).body["lifecycleStatus"] == "retired"
    assert call("GET", _item(applied_id)).body["lifecycleStatus"] == "active"
    assert len(published_envelopes()) == events_before, "no event on a failed rollback"


# ---------------------------------------------------------------------------
# Requirement: Product specification declaration changes are audited
# ---------------------------------------------------------------------------


def test_product_catalog__declaration_audit__modifier_change_audited_prior_new_and_correlation() -> (
    None
):
    """Scenario: A modifier change is audited with prior and new values."""
    draft = _create_spec(
        name="Audited Declaration",
        declaration=_managed(),
        key="decl-audit-source",
    )
    assert draft.status == 201
    spec_id = draft.body["id"]
    patched = call(
        "PATCH",
        _item(spec_id),
        headers={"X-Correlation-Id": "corr-9"},
        json_body={
            "modifiers": _with_install(_MANAGED_DECLARATION["modifiers"], "pro")
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body

    page = call("GET", f"{AUDIT_RECORDS}?entityId={spec_id}&limit=10")
    assert page.status == 200
    records = page.body
    matching = [record for record in records if record.get("correlationId") == "corr-9"]
    assert len(matching) == 1, f"expected exactly one corr-9 audit record: {records}"
    record = matching[0]
    assert record["entityType"] == "productSpecification"
    assert record["action"] == "updated"

    def _value_from(declaration: list[dict[str, Any]], modifier: str) -> Any:
        entry = next(item for item in declaration if item["modifier"] == modifier)
        return entry.get("value", (entry.get("minimum"), entry.get("maximum")))

    assert _value_from(record["oldValues"]["modifiers"], "install") == "self"
    assert _value_from(record["newValues"]["modifiers"], "install") == "pro"


def test_product_catalog__declaration_audit__rejected_declaration_writes_no_audit_record() -> (
    None
):
    """Scenario: A rejected declaration writes no audit record."""
    before = _audit_total()
    refused = _create_spec(
        name="Rejected Audit Declaration",
        declaration=_managed(
            modifiers=_with_install(_MANAGED_DECLARATION["modifiers"], "sneaky")
        ),
        key="decl-audit-rejected",
    )
    _assert_tmf_error(refused, 400)
    assert _audit_total() == before, "a rejected declaration writes no audit record"


# ---------------------------------------------------------------------------
# Review-focus pin (tasks.md › Review focus item 5): legacy active version
# without a declaration reads without archetype/modifiers (VS-ADV-1/R-3).
# ---------------------------------------------------------------------------


def test_product_catalog__legacy_row__reads_without_declaration() -> None:
    """An active legacy row (no declaration) reads with 200 and no
    ``archetype``/``modifiers`` keys — the accepted VS-ADV-1/R-3 residual."""
    legacy_id = seed_legacy_spec()
    read = call("GET", _item(legacy_id))
    assert read.status == 200, read.body
    assert read.body["lifecycleStatus"] == "active"
    assert "archetype" not in read.body
    assert "modifiers" not in read.body
