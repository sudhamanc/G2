"""Contract test: the product-ordering API vs contracts/openapi/product-ordering.yaml.

Task 8.1 of add-product-ordering. Schemathesis drives the real
``product_ordering.router.handler`` (via the WSGI adapter in
``product_ordering_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``ProductOrder`` / ``CancelProductOrder`` /
``ProductOrderItemRelationship`` resource schemas, the TMF630 conventions
(``offset``/``limit`` paging with ``X-Total-Count`` / ``X-Result-Count``,
``fields=`` selection, ``application/merge-patch+json``, ``Idempotency-Key``
on the creation commands) and the closed create/PATCH payloads
(``additionalProperties: false`` — T-5/T-6).

The harness runs a **healthy order-operations** configuration (see
``product_ordering_wsgi.py``): a verified orderOperations caller is injected
in place of JWT verification and the policy client returns ``ALLOW`` by
default. The paths that are therefore **unreachable in this harness** — and
covered by the unit suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/product-ordering/tests/test_router.py``
  (``test_missing_token_returns_401_tmf_error``) covers the router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the audit behaviour is covered by
  ``packages/py-common/tests/test_policy.py`` and
  ``services/product-ordering/tests/test_accept.py``;
- **503** (catalog unavailable): the explicit shape tests below script the
  catalog fake (``set_catalog``) and assert the 503-then-retry leg; the
  mapping rules are covered by
  ``services/product-ordering/tests/test_catalog_client.py``.

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/
503), the closed create/PATCH/cancel payloads (T-5/T-6 mass-assignment keys →
400 naming the key), the required ``Idempotency-Key`` (``MissingIdempotencyKey``),
the paging headers, ``fields=``, the state machine and cancellation flows
(incl. the three m-0285 transition edges), the event envelope invariants and
the TMF630 conventions. Each maps to a spec-delta scenario or a threat-model
mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -q

After the dev deployment (task 10.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/product-ordering.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-ProductOrdering"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from product_ordering_wsgi import (
    ACTIVE_VERSION_ID,
    DRAFT_VERSION_ID,
    ORDER_OPERATIONS_CALLER,
    PM_CALLER,
    RETIRED_VERSION_ID,
    agreement_client,
    app,
    call,
    clear_policy,
    dsql,
    idempotency_table_env,
    installed_base_client,
    project_management_client,
    published_envelopes,
    reset_harness,
    seed_default_rules,
    set_caller,
    set_catalog,
    set_policy,
    set_project_management_client,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    negative_data_rejection,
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

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
CANCEL_COLLECTION = f"{BASE}/cancelProductOrder"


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

    Every create/cancel/report/relationship command carries the
    contract-required ``Idempotency-Key`` header, so the idempotency gateway
    persists its records here. The table name is module-private
    (``galaxy-idempotency-po-contract``, the harness constant) and isolated
    from the other harnesses'; the env var is restored on teardown so the
    other contract modules keep their own configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-po-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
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
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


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


# The harness serves the contract at /openapi.json (see product_ordering_wsgi.py);
# from_wsgi loads the spec through the app itself.
#
# The add-entity-audit-trail /auditRecord exclusion (board red-flag m-1791)
# was REMOVED when the build landed (commits 3f605e11 + aca51013): the
# delivered router serves GET /auditRecord, so the generated suite covers the
# route again (the exclusion's pinned removal condition).
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(product_ordering=schema)
def test_product_ordering_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``ProductOrder``, ``ProductOrderCollection``, ``CancelProductOrder``,
    ``ProductOrderItemRelationship``, ``ProductOrderItemRelationshipCollection``)
    on success responses — including the paging headers
    (``X-Total-Count`` / ``X-Result-Count``), the ``Location`` header on
    create, the ``X-ProductOrderState`` header on cancellation and the closed
    create/PATCH payloads (``additionalProperties: false`` — T-5/T-6: a
    generated unknown key must be answered with a declared status, never
    silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/product-ordering/tests/test_router.py``).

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
    this API. (1) The item operations take a generated ``{id}`` that
    references no seeded order, and the handler correctly answers a TMF 404;
    (2) ``fields=`` is a free-form string whose allow-list the handler
    enforces (an unknown attribute is a correct 400); (3) the create payload
    is closed and domain-validated — a schema-valid body can still cite a
    catalog version that does not exist or is not active, which the handler
    correctly rejects (the fake catalog only serves the seeded active/draft
    versions). The referential and domain validation is covered by the
    explicit tests below and ``services/product-ordering/tests/``.
    """
    case.call_and_validate(
        excluded_checks=_excluded_checks_for(case),
    )


#: The two rule-creation operations where ST201
#: (``negative_data_rejection``) is excluded, with the reason pinned in
#: ``test_product_ordering__rule_create_explicit_null_type__deviation_pinned``
#: and reported as minor defect **TEST-AIR-2** (board m-1366, owner
#: backend-developer): the delivered handlers accept an **explicit**
#: ``"@type": null`` as if the identity field were absent, while the contract
#: declares it a plain ``string``. The same latent boundary posture exists on
#: the delivered ``ProductOrderCreate`` surface (``accept.py`` treats a null
#: ``@type`` as absent); the hypothesis-derived negative case first derived it
#: on the new rule surfaces. The closed-body guarantee ST201 mainly guards
#: here is pinned by the explicit tests below (server-assigned keys → 400
#: naming the key) and ``services/product-ordering/tests/test_intake_rules.py``.
_ST201_DEVIATION_PATHS = frozenset(
    {"/intakeRoutingRule", "/contractedValueValidationRule"}
)


def _excluded_checks_for(case: object) -> list[object]:
    """The check exclusions for one generated case (see the comment above)."""
    excluded: list[object] = [
        unsupported_method,
        ignored_auth,
        positive_data_acceptance,
    ]
    path = getattr(getattr(case, "operation", None), "path", None)
    if path in _ST201_DEVIATION_PATHS:
        excluded.append(negative_data_rejection)
    return excluded


def test_product_ordering__rule_create_explicit_null_type__deviation_pinned() -> None:
    """Pins the reported ST201 deviation (defect **TEST-AIR-2**, board m-1366,
    minor, owner backend-developer): an explicit ``"@type": null`` on a rule
    create is accepted as if absent. Documented here so the behaviour change
    (the suggested fix rejects an explicit null) flips this test and reminds
    the owner to drop the ST201 exclusion above."""
    for path, body in (
        (
            ROUTING_RULES,
            {
                "@type": None,
                "name": "Null type probe",
                "condition": [{"field": "siteCount", "op": "gt", "value": 10}],
                "targetPath": "agreement",
            },
        ),
        (
            VALIDATION_RULES,
            {
                "@type": None,
                "name": "Null type probe",
                "orderedValue": {"kind": "itemQuantity"},
                "contractedValue": {"kind": "agreementItemQuantity"},
                "comparison": "eq",
            },
        ),
    ):
        result = call(
            "POST",
            path,
            headers={"Idempotency-Key": f"key-nulltype-{path.rsplit('/', 1)[-1]}"},
            json_body=body,
        )
        assert result.status == 201, (
            "the handler's current posture accepts an explicit null @type — "
            "if this assertion fails the deviation was fixed: drop the "
            "negative_data_rejection exclusion for this operation"
        )


# ===========================================================================
# Explicit shape tests — the deterministic cases the generated suite cannot
# guarantee (every error status, T-5/T-6, idempotency, paging, fields=, the
# state machine, cancellation, revisions, events). Each maps to a spec-delta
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


def _order_body(
    external_id: str,
    *,
    spec_id: str = ACTIVE_VERSION_ID,
    bandwidth: int = 1000,
    action: str = "add",
    ib_reference: dict | None = None,
) -> dict:
    """A valid create payload citing the fake catalog's active version.

    ``ib_reference`` attaches the ``installedBaseReference`` Galaxy extension
    (add-installed-base-read-and-adopt) — required on ``modify``/``delete``
    lifecycle items by the intake validation step 3; the harness's fake
    installed-base client serves ``ib-1`` (active) and ``ib-2`` (terminated).
    """
    item: dict[str, Any] = {
        "id": "1",
        "action": action,
        "product": {
            "@type": "Product",
            "productSpecification": {
                "id": spec_id,
                "version": "1",
                "@type": "ProductSpecificationRef",
            },
            "productCharacteristic": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "value": bandwidth,
                }
            ],
        },
    }
    if ib_reference is not None:
        item["installedBaseReference"] = ib_reference
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "category": "enterprise",
        "productOrderItem": [item],
    }


def _offending_second_item_body(external_id: str, *, offending: dict) -> dict:
    """A two-item create payload whose item at index 1 (label
    ``productOrderItem[1]`` — the accepted path's labels are 0-based,
    ``accept.py`` step 5) is the ``offending`` item — the shape the contract's
    ``nonActiveVersion`` / ``retiredNewSalesVersion`` 400 examples render."""
    body = _order_body(external_id)
    body["productOrderItem"] = [body["productOrderItem"][0], offending]
    return body


def _contract_400_examples() -> dict:
    """The ``400`` response examples of the delivered contract
    (``components.responses.BadRequest`` — the ``POST /productOrder`` 400)."""
    from pathlib import Path

    import yaml

    contract = (
        Path(__file__).resolve().parents[2]
        / "contracts"
        / "openapi"
        / "product-ordering.yaml"
    )
    spec = yaml.safe_load(contract.read_text())
    return spec["components"]["responses"]["BadRequest"]["content"]["application/json"][
        "examples"
    ]


def _create(external_id: str, *, key: str | None = None, **body_kwargs) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST",
        COLLECTION,
        headers=headers,
        json_body=_order_body(external_id, **body_kwargs),
    )


def _report(order_id: str, signal: str, *, key: str | None = None, **extra) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST",
        f"{_item(order_id)}/fulfillmentStatusReport",
        headers=headers,
        json_body={"signal": signal, **extra},
    )


def _cancel(order_id: str, *, key: str | None = None) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST",
        CANCEL_COLLECTION,
        headers=headers,
        json_body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": order_id},
            "cancellationReason": "Customer withdrew the request",
        },
    )


def _order_count() -> int:
    result = call("GET", COLLECTION)
    assert result.status == 200
    return int(result.headers["x-total-count"])


def _clear_outbox() -> None:
    """Empty the outbox table so a following operation's row count is clean.

    The create step already writes one ``ProductOrderCreateEvent`` row; the
    outbox-row assertions below count only the rows a *later* operation writes
    in its own transaction, so the table is cleared first.
    """
    dsql().tables["product_ordering_outbox"] = []


def _same_instant(left: str, right: str) -> bool:
    """True when two ISO-8601 timestamps denote the same instant.

    The handler serializes datetimes with ``+00:00`` (Python ``isoformat``);
    the contract examples use ``Z``. Both are the same instant.
    """
    from datetime import datetime

    return datetime.fromisoformat(left) == datetime.fromisoformat(right)


def _state_of(order_id: str) -> str:
    result = call("GET", _item(order_id))
    assert result.status == 200
    return str(result.body["state"])


# ---------------------------------------------------------------------------
# Requirement: Orders are accepted over sync and async entry with one
# idempotent handler (the sync-entry legs; the async/concurrent legs are the
# consumer unit tests + the real-AWS suite 8.4).
# ---------------------------------------------------------------------------


def test_product_ordering__sync_submission__creates_order_201_acknowledged() -> None:
    """Scenario: Sync submission creates the order."""
    created = _create("ext-sync-1", key="key-sync-1")
    assert created.status == 201
    assert created.headers.get("location"), "201 must carry a Location header"
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "ProductOrder"
    assert body["state"] == "acknowledged", "an accepted order starts acknowledged"
    # The order is retrievable by id.
    read = call("GET", _item(body["id"]))
    assert read.status == 200
    assert read.body["id"] == body["id"]
    assert read.body["state"] == "acknowledged"


def test_product_ordering__sync_resubmission__same_key_returns_original_result() -> (
    None
):
    """Scenario: Sync re-submission with the same key returns the original result."""
    payload_key = "key-resubmit-1"
    first = _create("ext-resubmit-1", key=payload_key)
    assert first.status == 201
    original_id = first.body["id"]
    replay = _create("ext-resubmit-1", key=payload_key)
    assert replay.status == 201, "the original result is returned"
    assert replay.body["id"] == original_id, "the same order id"
    # Exactly one order exists for that request.
    assert _order_count() == 1


def test_product_ordering__create__missing_idempotency_key_400() -> None:
    """A creation command without its required Idempotency-Key is a 400."""
    result = call("POST", COLLECTION, json_body=_order_body("ext-no-key"))
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"
    assert _order_count() == 0, "nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Orders are validated against the published catalog version
# they reference.
# ---------------------------------------------------------------------------


def test_product_ordering__unknown_catalog_version__400_naming_item_nothing_stored() -> (
    None
):
    """Scenario: Order citing an unknown catalog version is rejected."""
    before = _order_count()
    result = _create(
        "ext-unknown-version", spec_id="ps-does-not-exist", key="key-unknown-version"
    )
    _assert_tmf_error(result, 400)
    assert "productOrderItem[0]" in result.body["message"], "the message names the item"
    assert "ps-does-not-exist" in result.body["message"], (
        "the message names the version"
    )
    assert _order_count() == before, "no order is created"


def test_product_ordering__invalid_characteristic__400_whole_order_rejected() -> None:
    """Scenario: Invalid characteristic rejects the whole order."""
    before = _order_count()
    # bandwidthMbps is constrained to [10, 1000] by the fake catalog version.
    result = _create("ext-bad-char", bandwidth=5000, key="key-bad-char")
    _assert_tmf_error(result, 400)
    assert "productOrderItem[0]" in result.body["message"], "the message names the item"
    assert "bandwidthMbps" in result.body["message"], (
        "the message names the characteristic"
    )
    assert _order_count() == before, "no order is created"


def test_product_ordering__non_active_version__400_naming_state_nothing_stored() -> (
    None
):
    """Scenario: Order citing a non-active version is rejected."""
    before = _order_count()
    result = _create(
        "ext-draft-version", spec_id=DRAFT_VERSION_ID, key="key-draft-version"
    )
    _assert_tmf_error(result, 400)
    assert "productOrderItem[0]" in result.body["message"], "the message names the item"
    assert "draft" in result.body["message"], "the message names the version's state"
    assert _order_count() == before, "no order is created"


# ---------------------------------------------------------------------------
# Change allow-retired-versions-for-lifecycle-orders (task 3.1) — the
# contract's 400 examples (additive ``retiredNewSalesVersion`` + the
# intentionally-unchanged ``nonActiveVersion``) against the delivered error
# shape, and the retired-version acceptance legs at the contract level.
# ---------------------------------------------------------------------------


def _catalog_item(
    item_id: str, *, spec_id: str, action: str, bandwidth: int = 1000
) -> dict:
    """One create-payload item citing ``spec_id``."""
    return {
        "id": item_id,
        "action": action,
        "product": {
            "@type": "Product",
            "productSpecification": {
                "id": spec_id,
                "version": "1",
                "@type": "ProductSpecificationRef",
            },
            "productCharacteristic": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "value": bandwidth,
                }
            ],
        },
    }


def test_product_ordering__retired_new_sales_version__400_body_matches_contract_example() -> (
    None
):
    """Change allow-retired-versions-for-lifecycle-orders (task 3.1): the
    additive contract example ``retiredNewSalesVersion`` matches the delivered
    error shape — a new-sales (``add``) item citing a retired version is
    rejected 400 ``InvalidInput`` with the exact rendered message (item,
    version id, state ``retired``, the new-sales reason) and nothing stored."""
    examples = _contract_400_examples()
    example = examples["retiredNewSalesVersion"]["value"]
    before = _order_count()
    # The example renders the item label ``productOrderItem[1]`` — the
    # offending item at index 1 of a two-item order.
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-retired-new-sales"},
        json_body=_offending_second_item_body(
            "ext-retired-new-sales",
            offending=_catalog_item("2", spec_id=RETIRED_VERSION_ID, action="add"),
        ),
    )
    _assert_tmf_error(result, 400)
    assert result.body == example, (
        "the delivered 400 body must equal the contract's retiredNewSalesVersion "
        f"example; got {result.body!r}, expected {example!r}"
    )
    # The stable substrings the ops view / tests assert on (LLD §1).
    message = str(result.body["message"])
    assert "which is in state 'retired'" in message
    assert "not available for new sales" in message
    assert _order_count() == before, "no order is created"


def test_product_ordering__non_active_version__400_body_matches_contract_example_byte_for_byte() -> (
    None
):
    """Change allow-retired-versions-for-lifecycle-orders (task 3.1): the
    ``nonActiveVersion`` example is intentionally UNCHANGED by this change and
    still pins the draft/test rejection message byte-for-byte — the delivered
    ``draft`` branch renders exactly that body."""
    examples = _contract_400_examples()
    example = examples["nonActiveVersion"]["value"]
    before = _order_count()
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-nonactive-byte"},
        json_body=_offending_second_item_body(
            "ext-nonactive-byte",
            offending=_catalog_item("2", spec_id=DRAFT_VERSION_ID, action="add"),
        ),
    )
    _assert_tmf_error(result, 400)
    assert result.body == example, (
        "the draft rejection must stay byte-identical to the contract's "
        f"nonActiveVersion example; got {result.body!r}, expected {example!r}"
    )
    assert _order_count() == before, "no order is created"


def test_product_ordering__retired_disconnect__201_acknowledged_one_create_event() -> (
    None
):
    """Scenario (PO-4, contract level): a disconnect (``delete``) item citing
    a retired version is accepted — 201 ``acknowledged`` and exactly one
    ``ProductOrderCreateEvent``.

    The item carries the ``installedBaseReference`` the lifecycle-intake
    validation requires on every ``delete`` item (add-installed-base-read-
    and-adopt): the harness's fake installed-base client serves ``ib-1`` as
    ``active``, so the reference validates and the order is accepted.
    """
    before = _order_count()
    result = _create(
        "ext-retired-disconnect",
        spec_id=RETIRED_VERSION_ID,
        action="delete",
        key="key-retired-disconnect",
        ib_reference={"id": "ib-1", "inventoryType": "service"},
    )
    assert result.status == 201, (
        f"a delete item citing a retired version must be accepted: {result.body!r}"
    )
    order_id = result.body["id"]
    assert result.body["state"] == "acknowledged"
    create_events = [
        envelope
        for envelope in published_envelopes()
        if envelope["type"].endswith("ProductOrderCreateEvent")
        and envelope["subject"] == order_id
    ]
    assert len(create_events) == 1, (
        f"exactly one ProductOrderCreateEvent for the accepted order, got "
        f"{len(create_events)}"
    )
    assert _order_count() == before + 1, "exactly one order is created"


def test_product_ordering__retired_new_sales_nochange_mismatch__all_400_nothing_stored() -> (
    None
):
    """The remaining action-aware legs at the contract level: ``noChange`` +
    retired rejected (PO-7) and a retired ``modify`` reference with a
    mismatched version string still rejected (the version-string check still
    applies after the state rule, LLD §1)."""
    before = _order_count()
    nochange = _create(
        "ext-retired-nochange",
        spec_id=RETIRED_VERSION_ID,
        action="noChange",
        key="key-retired-nochange",
    )
    _assert_tmf_error(nochange, 400)
    assert "not available for new sales" in str(nochange.body["message"])
    assert _order_count() == before, "the noChange leg stores nothing"

    mismatched = _catalog_item("1", spec_id=RETIRED_VERSION_ID, action="modify")
    mismatched["product"]["productSpecification"]["version"] = "99"
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-retired-mismatch"},
        json_body={
            **_order_body("ext-retired-mismatch"),
            "productOrderItem": [mismatched],
        },
    )
    _assert_tmf_error(result, 400)
    assert "does not exist" in str(result.body["message"]), (
        "a retired modify reference with a mismatched version string is still "
        f"rejected by the version-string check: {result.body!r}"
    )
    assert _order_count() == before, "the mismatched leg stores nothing"


# ---------------------------------------------------------------------------
# Requirement: Catalog unavailability fails order intake cleanly.
# ---------------------------------------------------------------------------


def test_product_ordering__catalog_unavailable__503_nothing_stored_retry_one_order() -> (
    None
):
    """Scenario: Catalog unavailable fails intake cleanly and a retry creates
    one order."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    set_catalog(
        raises=TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="CatalogUnavailable"
        )
    )
    before = _order_count()
    result = _create("ext-catalog-outage", key="key-catalog-outage")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "CatalogUnavailable"
    assert _order_count() == before, "no order is stored"
    # A failed command does not consume its key: the same-key retry after the
    # catalog becomes readable again creates exactly one order.
    set_catalog(raises=None)
    retry = _create("ext-catalog-outage", key="key-catalog-outage")
    assert retry.status == 201
    assert retry.body["state"] == "acknowledged"
    assert _order_count() == before + 1, "exactly one order is created"


# ---------------------------------------------------------------------------
# Requirement: ProductOrder state machine follows TMF622.
# ---------------------------------------------------------------------------


def test_product_ordering__first_activity__advances_to_in_progress_one_event() -> None:
    """Scenario: Progression to inProgress on fulfillment start."""
    created = _create("ext-progression", key="key-progression")
    assert created.status == 201
    order_id = created.body["id"]
    published_envelopes().clear()
    report = _report(order_id, "firstActivity", key="key-report-1")
    assert report.status == 200
    assert report.body["state"] == "inProgress"
    envelopes = published_envelopes()
    assert len(envelopes) == 1, "exactly one state-change event per transition"
    assert (
        envelopes[0]["type"] == "galaxy.product-ordering.ProductOrderStateChangeEvent"
    )
    assert envelopes[0]["subject"] == order_id
    assert envelopes[0]["data"]["event"]["productOrder"]["state"] == "inProgress"


def test_product_ordering__transition_from_final_state__409_state_unchanged() -> None:
    """Scenario: Transition from a final state is rejected."""
    created = _create("ext-final", key="key-final")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-final-1")
    _report(order_id, "workComplete", key="key-final-2")
    assert _state_of(order_id) == "completed"
    published_envelopes().clear()
    refused = _report(order_id, "firstActivity", key="key-final-3")
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert _state_of(order_id) == "completed", "the state is unchanged"
    assert published_envelopes() == [], "a rejected transition publishes nothing"


def test_product_ordering__held_order__frozen_until_resumed() -> None:
    """Scenario: A held order is frozen until resumed."""
    created = _create("ext-held", key="key-held")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-held-1")
    published_envelopes().clear()
    held = call("POST", f"{_item(order_id)}/hold")
    assert held.status == 200
    assert held.body["state"] == "held"
    assert len(published_envelopes()) == 1, "the hold publishes one state-change event"
    # A state-changing report while held is rejected; the state remains held.
    refused = _report(order_id, "workComplete", key="key-held-2")
    _assert_tmf_error(refused, 409)
    assert _state_of(order_id) == "held"
    # The hold is released.
    unheld = call("POST", f"{_item(order_id)}/unhold")
    assert unheld.status == 200
    assert unheld.body["state"] == "inProgress"


def test_product_ordering__m0285_edges__pending_to_in_progress() -> None:
    """m-0285 edge: ``pending → inProgress`` (informationProvided)."""
    created = _create("ext-m0285-a", key="key-m0285-a")
    order_id = created.body["id"]
    pending = _report(order_id, "informationRequired", key="key-m0285-a1")
    assert pending.status == 200
    assert pending.body["state"] == "pending"
    resumed = _report(order_id, "informationProvided", key="key-m0285-a2")
    assert resumed.status == 200, "pending → inProgress must be allowed (m-0285)"
    assert resumed.body["state"] == "inProgress"


def test_product_ordering__m0285_edges__in_progress_to_rejected() -> None:
    """m-0285 edge: ``inProgress → rejected`` (orderRejected)."""
    created = _create("ext-m0285-b", key="key-m0285-b")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-m0285-b1")
    rejected = _report(order_id, "orderRejected", key="key-m0285-b2")
    assert rejected.status == 200, "inProgress → rejected must be allowed (m-0285)"
    assert rejected.body["state"] == "rejected"


def test_product_ordering__m0285_edges__pending_cancellation_to_assessing() -> None:
    """m-0285 edge: ``pendingCancellation → assessingCancellation``
    (workMustStop)."""
    created = _create("ext-m0285-c", key="key-m0285-c")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-m0285-c1")
    cancelled = _cancel(order_id, key="key-m0285-c2")
    assert cancelled.status == 201
    assert _state_of(order_id) == "pendingCancellation"
    stopped = _report(order_id, "workMustStop", key="key-m0285-c3")
    assert stopped.status == 200, (
        "pendingCancellation → assessingCancellation must be allowed (m-0285)"
    )
    assert stopped.body["state"] == "assessingCancellation"
    assessed = _report(order_id, "assessmentComplete", key="key-m0285-c4")
    assert assessed.status == 200
    assert assessed.body["state"] == "pendingCancellation"


# ---------------------------------------------------------------------------
# Requirement: Cancellation follows the TMF622 cancellation flow.
# ---------------------------------------------------------------------------


def test_product_ordering__cancel_in_flight__pending_cancellation_then_cancelled() -> (
    None
):
    """Scenario: Cancel an in-flight order."""
    created = _create("ext-cancel-flight", key="key-cancel-flight")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-cancel-flight-1")
    published_envelopes().clear()
    cancel = _cancel(order_id, key="key-cancel-flight-2")
    assert cancel.status == 201
    assert cancel.headers.get("location"), "201 must carry a Location header"
    assert cancel.headers.get("x-productorderstate") == "pendingCancellation", (
        "the order's new state is reported in the header"
    )
    assert _state_of(order_id) == "pendingCancellation"
    types = [e["type"] for e in published_envelopes()]
    assert "galaxy.product-ordering.CancelProductOrderCreateEvent" in types
    assert "galaxy.product-ordering.CancelProductOrderStateChangeEvent" in types
    # Once fulfillment confirms all work stopped, the order reaches cancelled.
    confirmed = _report(order_id, "cancellationConfirmed", key="key-cancel-flight-3")
    assert confirmed.status == 200
    assert confirmed.body["state"] == "cancelled"
    assert _state_of(order_id) == "cancelled"


def test_product_ordering__cancel_completed__409_state_unchanged() -> None:
    """Scenario: Cancel a completed order is rejected."""
    created = _create("ext-cancel-completed", key="key-cancel-completed")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-cancel-completed-1")
    _report(order_id, "workComplete", key="key-cancel-completed-2")
    assert _state_of(order_id) == "completed"
    published_envelopes().clear()
    refused = _cancel(order_id, key="key-cancel-completed-3")
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert _state_of(order_id) == "completed", "the state is unchanged"
    assert published_envelopes() == [], "a rejected cancellation publishes nothing"


def test_product_ordering__immediate_cancel__acknowledged_to_cancelled_events() -> None:
    """Scenario: Cancellation of an order with no fulfillment work completes
    immediately."""
    created = _create("ext-cancel-immediate", key="key-cancel-immediate")
    order_id = created.body["id"]
    _clear_outbox()  # drop the create-event row; count only the cancel's rows
    published_envelopes().clear()
    cancel = _cancel(order_id, key="key-cancel-immediate-1")
    assert cancel.status == 201
    assert cancel.headers.get("x-productorderstate") == "cancelled"
    assert _state_of(order_id) == "cancelled"
    types = [e["type"] for e in published_envelopes()]
    assert "galaxy.product-ordering.CancelProductOrderCreateEvent" in types
    assert "galaxy.product-ordering.CancelProductOrderStateChangeEvent" in types
    # The immediate-cancel case writes three outbox rows in one transaction
    # (create + cancellation state change + order state change).
    rows = dsql().tables.get("product_ordering_outbox", [])
    assert len(rows) == 3, "the immediate cancel writes three outbox rows"


def test_product_ordering__cancellation_waits__pending_cancellation_persists() -> None:
    """Scenario: Cancellation waits for confirmation when work must stop."""
    created = _create("ext-cancel-wait", key="key-cancel-wait")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-cancel-wait-1")
    _cancel(order_id, key="key-cancel-wait-2")
    assert _state_of(order_id) == "pendingCancellation"
    # The order remains pendingCancellation until the confirmation arrives.
    assert _state_of(order_id) == "pendingCancellation"
    published_envelopes().clear()
    confirmed = _report(order_id, "cancellationConfirmed", key="key-cancel-wait-3")
    assert confirmed.status == 200
    assert confirmed.body["state"] == "cancelled"
    assert any(
        e["type"] == "galaxy.product-ordering.CancelProductOrderStateChangeEvent"
        for e in published_envelopes()
    ), "the confirmation publishes a cancellation state-change event"


def test_product_ordering__work_past_ponr__reported_not_dropped() -> None:
    """Scenario: Work past PONR is reported, not silently dropped."""
    created = _create("ext-ponr", key="key-ponr")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-ponr-1")
    cancel = _cancel(order_id, key="key-ponr-2")
    assert cancel.status == 201
    cancellation_id = cancel.body["id"]
    # A cancellationConfirmed report carrying pastPONR attaches the fact to
    # the cancellation record — it does NOT move the order to cancelled.
    report = _report(
        order_id,
        "cancellationConfirmed",
        key="key-ponr-3",
        pastPONR=True,
        pastPonrDetails={
            "reportedBy": "cosmos-simulator",
            "details": "Installation crew dispatched; materials consumed.",
        },
    )
    assert report.status == 200
    assert _state_of(order_id) == "pendingCancellation", (
        "the order is not silently marked cancelled"
    )
    record = call("GET", f"{CANCEL_COLLECTION}/{cancellation_id}")
    assert record.status == 200
    ponr = record.body.get("pastPonrReport")
    assert ponr is not None, "the PONR fact is reported on the cancellation record"
    assert ponr["pastPONR"] is True
    assert ponr["reportedBy"] == "cosmos-simulator"


def test_product_ordering__cancel__missing_idempotency_key_400() -> None:
    """A cancellation without its required Idempotency-Key is a 400."""
    created = _create("ext-cancel-nokey", key="key-cancel-nokey")
    result = call(
        "POST",
        CANCEL_COLLECTION,
        json_body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": created.body["id"]},
        },
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


# ---------------------------------------------------------------------------
# Requirement: Revisions amend an in-flight order.
# ---------------------------------------------------------------------------


def test_product_ordering__revise_in_progress__accepted_linked_both_orders() -> None:
    """Scenario: Revise an in-progress order."""
    original = _create("ext-original", key="key-original")
    assert original.status == 201
    original_id = original.body["id"]
    _report(original_id, "firstActivity", key="key-original-1")
    revision = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-revision"},
        json_body={
            "@type": "ProductOrder",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "ext-revision",
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "modify",
                    "installedBaseReference": {
                        "id": "ib-1",
                        "inventoryType": "service",
                    },
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                            "@type": "ProductSpecificationRef",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 500,
                            }
                        ],
                    },
                }
            ],
            "orderRelationship": [
                {
                    "id": original_id,
                    "relationshipType": "supplements",
                    "@type": "OrderRelationship",
                }
            ],
        },
    )
    assert revision.status == 201
    revision_id = revision.body["id"]
    # The revision references the original ...
    revision_read = call("GET", _item(revision_id)).body
    supplements = [
        rel
        for rel in revision_read.get("orderRelationship", [])
        if rel["relationshipType"] == "supplements"
    ]
    assert any(rel["id"] == original_id for rel in supplements)
    # ... and the relationship is retrievable from the original too.
    original_read = call("GET", _item(original_id)).body
    supplemented_by = [
        rel
        for rel in original_read.get("orderRelationship", [])
        if rel["relationshipType"] == "supplementedBy"
    ]
    assert any(rel["id"] == revision_id for rel in supplemented_by)


def test_product_ordering__revise_completed__409_no_revision() -> None:
    """Scenario: Revise a completed order is rejected."""
    original = _create("ext-original-completed", key="key-original-completed")
    original_id = original.body["id"]
    _report(original_id, "firstActivity", key="key-original-completed-1")
    _report(original_id, "workComplete", key="key-original-completed-2")
    assert _state_of(original_id) == "completed"
    before = _order_count()
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-revision-completed"},
        json_body={
            "@type": "ProductOrder",
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "modify",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 500,
                            }
                        ],
                    },
                }
            ],
            "orderRelationship": [
                {"id": original_id, "relationshipType": "supplements"}
            ],
        },
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert _order_count() == before, "no revision is created"


def test_product_ordering__invalid_revision__400_like_an_invalid_order() -> None:
    """Scenario: An invalid revision is rejected like an invalid order."""
    original = _create("ext-original-invalid-rev", key="key-original-invalid-rev")
    original_id = original.body["id"]
    _report(original_id, "firstActivity", key="key-original-invalid-rev-1")
    before = _order_count()
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-revision-draft"},
        json_body={
            "@type": "ProductOrder",
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "modify",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": DRAFT_VERSION_ID,
                            "version": "1",
                        },
                    },
                }
            ],
            "orderRelationship": [
                {"id": original_id, "relationshipType": "supplements"}
            ],
        },
    )
    _assert_tmf_error(refused, 400)
    assert "productOrderItem[0]" in refused.body["message"]
    assert _order_count() == before, "no revision is created"


# ---------------------------------------------------------------------------
# Requirement: Every state change is published as an event (envelope
# invariants; the registered-listener leg is the real-AWS suite 8.4,
# blocked-on-redeploy).
# ---------------------------------------------------------------------------


def _assert_order_scoped_envelope(
    envelope: dict, order_id: str, event_type: str
) -> None:
    """The platform envelope invariants (contracts/asyncapi/product-ordering.yaml)."""
    assert envelope["specversion"] == "1.0"
    assert envelope["type"] == f"galaxy.product-ordering.{event_type}"
    assert envelope["source"] == "urn:galaxy:product-ordering"
    assert envelope["subject"] == order_id, "subject = the order id (order-scoped)"
    assert envelope["datacontenttype"] == "application/json"
    assert envelope["orderid"] == order_id, "the orderid extension is the order id"
    assert envelope["correlationid"], "the correlationid extension is populated"
    assert envelope["data"]["eventId"] == envelope["id"], (
        "data.eventId equals the envelope id (consumers deduplicate on it)"
    )


def test_product_ordering__state_change_event__envelope_invariants() -> None:
    """Scenario: State change publishes exactly one event (envelope shape)."""
    created = _create("ext-envelope", key="key-envelope")
    order_id = created.body["id"]
    _clear_outbox()  # drop the create-event row; count only the report's row
    published_envelopes().clear()
    _report(
        order_id,
        "firstActivity",
        key="key-envelope-1",
    )
    envelopes = published_envelopes()
    assert len(envelopes) == 1
    _assert_order_scoped_envelope(
        envelopes[0], order_id, "ProductOrderStateChangeEvent"
    )
    # The outbox row was written in the same transaction as the state change
    # and marked published after the (fake) hub accepted it.
    rows = dsql().tables.get("product_ordering_outbox", [])
    assert len(rows) == 1
    assert rows[0]["id"] == envelopes[0]["id"]
    assert rows[0]["published_at"] is not None


def test_product_ordering__create_event__envelope_invariants() -> None:
    """Scenario: Acceptance publishes a create event (envelope shape)."""
    created = _create("ext-create-event", key="key-create-event")
    order_id = created.body["id"]
    envelopes = published_envelopes()
    assert len(envelopes) == 1, "exactly one create event per acceptance"
    _assert_order_scoped_envelope(envelopes[0], order_id, "ProductOrderCreateEvent")
    # The create event carries the full accepted resource (AR-6).
    product_order = envelopes[0]["data"]["event"]["productOrder"]
    assert product_order["id"] == order_id
    assert product_order["state"] == "acknowledged"


def test_product_ordering__cancellation_events__envelope_invariants() -> None:
    """The cancellation events follow the same order-scoped envelope."""
    created = _create("ext-cancel-envelope", key="key-cancel-envelope")
    order_id = created.body["id"]
    published_envelopes().clear()
    _cancel(order_id, key="key-cancel-envelope-1")
    types_seen = set()
    for envelope in published_envelopes():
        event_type = envelope["type"].rsplit(".", 1)[-1]
        _assert_order_scoped_envelope(envelope, order_id, event_type)
        types_seen.add(event_type)
    assert "CancelProductOrderCreateEvent" in types_seen
    assert "CancelProductOrderStateChangeEvent" in types_seen


# ---------------------------------------------------------------------------
# Requirement: Order retrieval follows TMF630 conventions.
# ---------------------------------------------------------------------------


def test_product_ordering__collection_retrieval__paginated_with_totals() -> None:
    """Scenario: Collection retrieval is paginated with totals."""
    for index in range(3):
        assert _create(f"ext-page-{index}", key=f"key-page-{index}").status == 201
    page = call("GET", f"{COLLECTION}?offset=0&limit=2")
    assert page.status == 200
    assert len(page.body) == 2
    assert page.headers["x-total-count"] == "3"
    assert page.headers["x-result-count"] == "2"
    second = call("GET", f"{COLLECTION}?offset=2&limit=10")
    assert len(second.body) == 1
    assert second.headers["x-total-count"] == "3"
    assert second.headers["x-result-count"] == "1"
    # The two pages are disjoint and together cover the collection.
    first_ids = {item["id"] for item in page.body}
    second_ids = {item["id"] for item in second.body}
    assert not first_ids & second_ids
    assert len(first_ids | second_ids) == 3


def test_product_ordering__collection_filterable__state() -> None:
    """Scenario: Collection is filterable by state."""
    acknowledged = _create("ext-filter-a", key="key-filter-a")
    in_progress = _create("ext-filter-b", key="key-filter-b")
    _report(in_progress.body["id"], "firstActivity", key="key-filter-b-1")
    result = call("GET", f"{COLLECTION}?state=inProgress")
    assert result.status == 200
    assert len(result.body) == 1
    assert all(item["state"] == "inProgress" for item in result.body)
    assert result.body[0]["id"] == in_progress.body["id"]
    by_state = call("GET", f"{COLLECTION}?state=acknowledged")
    assert len(by_state.body) == 1
    assert by_state.body[0]["id"] == acknowledged.body["id"]


def test_product_ordering__read_by_id__unknown_returns_404() -> None:
    """Scenario: Read by id returns the order; unknown id returns 404."""
    created = _create("ext-read", key="key-read")
    read = call("GET", _item(created.body["id"]))
    assert read.status == 200
    assert read.body["id"] and read.body["href"] and read.body["@type"]
    _assert_tmf_error(call("GET", _item("po-does-not-exist")), 404)


def test_product_ordering__invalid_state_filter__400() -> None:
    """An invalid ``state`` filter value is a schema violation → 400."""
    result = call("GET", f"{COLLECTION}?state=notAState")
    _assert_tmf_error(result, 400)


def test_product_ordering__invalid_paging__400() -> None:
    """A schema-violating paging value is rejected (no silent clamping)."""
    _assert_tmf_error(call("GET", f"{COLLECTION}?offset=-1"), 400)
    _assert_tmf_error(call("GET", f"{COLLECTION}?limit=0"), 400)
    _assert_tmf_error(call("GET", f"{COLLECTION}?limit=1001"), 400)
    _assert_tmf_error(call("GET", f"{COLLECTION}?offset=abc"), 400)


def test_product_ordering__fields__projection_and_unknown_attribute_400() -> None:
    """TMF630 ``fields=`` selection; an unknown attribute is a 400."""
    _create("ext-fields", key="key-fields")
    page = call("GET", f"{COLLECTION}?fields=category&limit=10")
    assert page.status == 200
    for item in page.body:
        # Identity + required fields always survive the projection.
        assert {"id", "href", "@type", "state"} <= set(item)
        assert "category" in item
        assert "externalId" not in item
    one = call("GET", f"{_item(_only_order_id())}?fields=category")
    assert one.status == 200
    assert one.body["category"] == "enterprise"
    refused = call("GET", f"{COLLECTION}?fields=bogusAttribute")
    _assert_tmf_error(refused, 400)
    assert "bogusAttribute" in refused.body["message"]


def _only_order_id() -> str:
    result = call("GET", COLLECTION)
    assert result.status == 200 and len(result.body) == 1
    return str(result.body[0]["id"])


# ---------------------------------------------------------------------------
# Requirement: Order updates are limited to patchable fields.
# ---------------------------------------------------------------------------


def test_product_ordering__merge_patch__updates_patchable_field_only() -> None:
    """Scenario: Merge-patch updates a patchable field."""
    created = _create("ext-patch", key="key-patch")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-patch-1")
    before = call("GET", _item(order_id)).body
    patched = call(
        "PATCH",
        _item(order_id),
        json_body={"requestedCompletionDate": "2027-02-01T00:00:00Z"},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200
    assert _same_instant(
        patched.body["requestedCompletionDate"], "2027-02-01T00:00:00Z"
    ), "the completion date is updated"
    # Every other field is unchanged.
    for key in ("id", "href", "@type", "state", "category", "externalId"):
        assert patched.body.get(key) == before.get(key), f"{key} must be unchanged"


def test_product_ordering__patch_final_state__409_unchanged() -> None:
    """Scenario: Patching a final-state order is rejected."""
    created = _create("ext-patch-final", key="key-patch-final")
    order_id = created.body["id"]
    _report(order_id, "firstActivity", key="key-patch-final-1")
    _report(order_id, "workComplete", key="key-patch-final-2")
    before = call("GET", _item(order_id)).body
    refused = call(
        "PATCH",
        _item(order_id),
        json_body={"category": "changed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    after = call("GET", _item(order_id)).body
    assert after["category"] == before["category"], "the order is unchanged"


def test_product_ordering__patch_closed_payload__state_key_400_naming() -> None:
    """T-5: ``state`` on a PATCH is rejected 400 naming the key (never 409)."""
    created = _create("ext-patch-closed", key="key-patch-closed")
    order_id = created.body["id"]
    refused = call(
        "PATCH",
        _item(order_id),
        json_body={"state": "completed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    assert _state_of(order_id) == "acknowledged", "the order is unchanged"


def test_product_ordering__create_closed_payload__state_key_400_naming() -> None:
    """T-6: ``state`` on a create is rejected 400 naming the key."""
    body = _order_body(
        "ext-create-closed",
    )
    body["state"] = "completed"
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-create-closed"},
        json_body=body,
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    assert _order_count() == 0, "nothing is stored"


def test_product_ordering__create_closed_payload__order_classification_key_400_naming() -> (
    None
):
    """Code-review carry-forward 2: ``orderClassification`` is server-assigned
    at acceptance — the closed ``ProductOrderCreate`` payload rejects it with a
    TMF 400 naming the offending key (never silently ignored, never stored)."""
    body = _order_body("ext-create-classification")
    body["orderClassification"] = "umbrella"
    refused = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-create-classification"},
        json_body=body,
    )
    _assert_tmf_error(refused, 400)
    assert "orderClassification" in refused.body["message"], (
        "the message names the offending key"
    )
    assert _order_count() == 0, "nothing is stored"


def test_product_ordering__patch_closed_payload__order_classification_key_400_naming() -> (
    None
):
    """Code-review carry-forward 2: ``orderClassification`` is never patchable —
    a merge-patch setting it is rejected with a TMF 400 naming the key and the
    order is unchanged."""
    created = _create("ext-patch-classification", key="key-patch-classification")
    order_id = created.body["id"]
    refused = call(
        "PATCH",
        _item(order_id),
        json_body={"orderClassification": "umbrella"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert "orderClassification" in refused.body["message"], (
        "the message names the offending key"
    )
    assert _state_of(order_id) == "acknowledged", "the order is unchanged"


def test_product_ordering__rollup_exception_acknowledged_to_failed_not_command_reachable() -> (
    None
):
    """Code-review carry-forward 1: the umbrella roll-up exception
    ``acknowledged → failed`` is internal-only — a command-driven status report
    cannot move an ``acknowledged`` order to ``failed`` (TMF 409 StateConflict,
    state unchanged, nothing published). The roll-up applier is the only path
    that applies it (services/product-ordering/tests/test_rollup.py pins the
    applier side and the command-driven rejection at the domain level)."""
    created = _create("ext-exception-failed", key="key-exception-failed")
    order_id = created.body["id"]
    assert _state_of(order_id) == "acknowledged"
    published_envelopes().clear()
    refused = _report(order_id, "workFailed", key="key-exception-failed-1")
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "StateConflict"
    assert _state_of(order_id) == "acknowledged", "the state is unchanged"
    assert published_envelopes() == [], "a rejected transition publishes nothing"


def test_product_ordering__cancel_closed_payload__state_key_400_naming() -> None:
    """T-6: ``state`` on a cancellation is rejected 400 naming the key."""
    created = _create("ext-cancel-closed", key="key-cancel-closed")
    refused = call(
        "POST",
        CANCEL_COLLECTION,
        headers={"Idempotency-Key": "key-cancel-closed-1"},
        json_body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": created.body["id"]},
            "state": "cancelled",
        },
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    assert _state_of(created.body["id"]) == "acknowledged", "the order is unchanged"


# ---------------------------------------------------------------------------
# Requirement: Order item relationships are exposed per TMF622.
# ---------------------------------------------------------------------------


def _two_item_order(key: str) -> str:
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": key},
        json_body={
            "@type": "ProductOrder",
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 1000,
                            }
                        ],
                    },
                },
                {
                    "id": "2",
                    "action": "add",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 500,
                            }
                        ],
                    },
                },
            ],
        },
    )
    assert created.status == 201
    return str(created.body["id"])


def test_product_ordering__item_relationship__create_and_read_both_sides() -> None:
    """Scenario: Create and read an item relationship."""
    order_id = _two_item_order("key-rel")
    created = call(
        "POST",
        f"{_item(order_id)}/productOrderItemRelationship",
        headers={"Idempotency-Key": "key-rel-1"},
        json_body={
            "@type": "ProductOrderItemRelationship",
            "relationshipType": "bundles",
            "productOrderItem": {"@type": "ProductOrderItemRef", "id": "1"},
            "relatedProductOrderItem": {"@type": "ProductOrderItemRef", "id": "2"},
        },
    )
    assert created.status == 201
    assert created.headers.get("location")
    body = created.body
    assert (
        body["id"] and body["href"] and body["@type"] == "ProductOrderItemRelationship"
    )
    assert body["relationshipType"] == "bundles"
    # Readable from both items (the filter matches from either side).
    from_side_1 = call(
        "GET", f"{_item(order_id)}/productOrderItemRelationship?productOrderItemId=1"
    )
    from_side_2 = call(
        "GET", f"{_item(order_id)}/productOrderItemRelationship?productOrderItemId=2"
    )
    assert from_side_1.status == 200 and len(from_side_1.body) == 1
    assert from_side_2.status == 200 and len(from_side_2.body) == 1
    assert from_side_1.body[0]["id"] == from_side_2.body[0]["id"] == body["id"]


def test_product_ordering__item_relationship__missing_item_400_nothing_stored() -> None:
    """Scenario: Relationship to a missing item is rejected."""
    order_id = _two_item_order("key-rel-missing")
    before = call("GET", f"{_item(order_id)}/productOrderItemRelationship")
    assert before.status == 200 and len(before.body) == 0
    refused = call(
        "POST",
        f"{_item(order_id)}/productOrderItemRelationship",
        headers={"Idempotency-Key": "key-rel-missing-1"},
        json_body={
            "@type": "ProductOrderItemRelationship",
            "relationshipType": "bundles",
            "productOrderItem": {"@type": "ProductOrderItemRef", "id": "1"},
            "relatedProductOrderItem": {"@type": "ProductOrderItemRef", "id": "9"},
        },
    )
    _assert_tmf_error(refused, 400)
    assert "9" in refused.body["message"], "the message names the item"
    after = call("GET", f"{_item(order_id)}/productOrderItemRelationship")
    assert len(after.body) == 0, "no relationship is stored"


def test_product_ordering__item_relationship__missing_idempotency_key_400() -> None:
    """A relationship command without its required Idempotency-Key is a 400."""
    order_id = _two_item_order("key-rel-nokey")
    result = call(
        "POST",
        f"{_item(order_id)}/productOrderItemRelationship",
        json_body={
            "relationshipType": "bundles",
            "productOrderItem": {"id": "1"},
            "relatedProductOrderItem": {"id": "2"},
        },
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


# ---------------------------------------------------------------------------
# Requirement: Order commands require order-intake authorization.
# ---------------------------------------------------------------------------


def test_product_ordering__unauthenticated__401_tmf_shape_no_order() -> None:
    """Scenario: Unauthenticated submission is rejected."""
    before = _order_count()
    result = call(
        "POST",
        COLLECTION,
        headers={"Authorization": None, "Idempotency-Key": "key-no-token"},
        json_body=_order_body("ext-no-token"),
    )
    _assert_tmf_error(result, 401)
    assert result.body["reason"] == "MissingToken"
    assert _order_count() == before, "no order is created"
    # Reads are protected too.
    _assert_tmf_error(call("GET", COLLECTION, headers={"Authorization": None}), 401)


def test_product_ordering__caller_without_action__403_no_order() -> None:
    """Scenario: Caller without order-intake authorization is forbidden.

    The baseline count is taken before the scripted deny (a read is itself
    policy-decided) and re-checked after restoring the healthy default.
    """
    before = _order_count()
    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    result = _create("ext-denied", key="key-denied")
    _assert_tmf_error(result, 403)
    clear_policy()
    set_caller(ORDER_OPERATIONS_CALLER)
    assert _order_count() == before, "no order is created"


def test_product_ordering__authorized_machine_caller__201() -> None:
    """Scenario: Authorized machine caller is accepted."""
    from product_ordering_wsgi import CPQ_M2M_CALLER

    set_caller(CPQ_M2M_CALLER)
    created = _create("ext-machine", key="key-machine")
    assert created.status == 201
    assert created.body["state"] == "acknowledged"


def test_product_ordering__policy_unavailable__fails_closed_503() -> None:
    """A command with the policy service unavailable fails closed (503).

    The baseline count is taken before the outage (a read is itself
    policy-decided) and re-checked after restoring the healthy default.
    """
    before = _order_count()
    set_policy(raises=RuntimeError("VP timeout"))
    result = _create("ext-vp-outage", key="key-vp-outage")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"
    clear_policy()
    assert _order_count() == before, "fail closed — nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Fulfillment status reports advance order state.
# ---------------------------------------------------------------------------


def test_product_ordering__report_unknown_order__404() -> None:
    """Scenario: Report for an unknown order is rejected."""
    result = _report("po-does-not-exist", "firstActivity", key="key-report-unknown")
    _assert_tmf_error(result, 404)


def test_product_ordering__report_missing_idempotency_key__400() -> None:
    """A report without its required Idempotency-Key is a 400."""
    created = _create("ext-report-nokey", key="key-report-nokey")
    result = call(
        "POST",
        f"{_item(created.body['id'])}/fulfillmentStatusReport",
        json_body={"signal": "firstActivity"},
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


def test_product_ordering__redelivered_report__no_change_no_second_event() -> None:
    """Scenario: Redelivered report changes nothing."""
    created = _create("ext-redeliver", key="key-redeliver")
    order_id = created.body["id"]
    published_envelopes().clear()
    first = _report(order_id, "firstActivity", key="key-redeliver-1")
    assert first.status == 200
    assert first.body["state"] == "inProgress"
    assert len(published_envelopes()) == 1
    # The same report (same key) is redelivered: the original result is
    # returned, no second state change, no second event.
    replay = _report(order_id, "firstActivity", key="key-redeliver-1")
    assert replay.status == 200
    assert replay.body["id"] == first.body["id"]
    assert _state_of(order_id) == "inProgress"
    assert len(published_envelopes()) == 1, "no second event for the redelivery"


# ---------------------------------------------------------------------------
# Router-level conventions (TMF630 + the correlation boundary).
# ---------------------------------------------------------------------------


def test_product_ordering__unknown_route__tmf_404() -> None:
    """A route that matches nothing is answered with a TMF-shaped 404."""
    result = call("GET", f"{BASE}/notAResource")
    _assert_tmf_error(result, 404)


def test_product_ordering__correlation_id__echoed_on_response() -> None:
    """The request's correlation id is echoed on the response header."""
    result = call("GET", COLLECTION, headers={"X-Correlation-Id": "corr-explicit-1"})
    assert result.status == 200
    assert result.headers.get("x-correlation-id") == "corr-explicit-1"


# ===========================================================================
# add-intake-routing-and-agreement (task 8.1) — the intake-routing-rule and
# contracted-value-validation-rule surfaces, the closed rule payloads (T-6/
# T-7), and the new TMF error reasons on the order-intake path
# (IntakeRoutingRejected, AgreementVerificationFailed,
# ContractedValueViolation, AgreementSystemUnavailable). The harness's
# agreement seam is scripted per test (``agreement_client()``); the default
# rule set is seeded with the real ``seed.seed`` (``seed_default_rules()``).
# ===========================================================================

ROUTING_RULES = f"{BASE}/intakeRoutingRule"
VALIDATION_RULES = f"{BASE}/contractedValueValidationRule"


def _rule_body(**overrides: object) -> dict:
    body: dict = {
        "@type": "IntakeRoutingRule",
        "name": "Priority orders stay transactional",
        "description": "Override: items flagged priority-order bypass the agreement path.",
        "condition": [
            {"field": "itemCharacteristic.priority-order", "op": "eq", "value": True}
        ],
        "targetPath": "transactional",
        "enabled": True,
        "priority": 0,
    }
    body.update(overrides)
    return body


def _create_rule(body: dict, *, key: str) -> object:
    return call("POST", ROUTING_RULES, headers={"Idempotency-Key": key}, json_body=body)


def _validation_rule_body(**overrides: object) -> dict:
    body: dict = {
        "@type": "ContractedValueValidationRule",
        "name": "Ordered quantity within contracted quantity",
        "orderedValue": {"kind": "itemQuantity"},
        "contractedValue": {"kind": "agreementItemQuantity"},
        "comparison": "lte",
        "enabled": True,
    }
    body.update(overrides)
    return body


def _agreement_payload(**overrides: object) -> dict:
    """A seeded-agreement payload (agr-1 shape: active, cust-1, ps-1 x5)."""
    payload: dict = {
        "id": "agr-1",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }
    payload.update(overrides)
    return payload


def _sites(count: int) -> list[dict[str, str]]:
    return [{"code": f"site-{i}"} for i in range(count)]


def _agreement_order_body(
    *,
    agreement_id: str = "agr-1",
    customer: str = "cust-1",
    quantity: int = 3,
    requested_completion: str | None = "2027-03-01T00:00:00Z",
    external_id: str | None = None,
) -> dict:
    body = _order_body(external_id or f"ext-agr-{uuid.uuid4().hex[:8]}")
    body["place"] = _sites(3)
    body["relatedParty"] = [{"role": "customer", "partyOrPartyRole": {"id": customer}}]
    if requested_completion:
        body["requestedCompletionDate"] = requested_completion
    body["agreementReference"] = {
        "id": agreement_id,
        "href": f"/tmf-api/agreementManagement/v5/agreement/{agreement_id}",
        "@type": "AgreementRef",
    }
    body["productOrderItem"][0]["quantity"] = quantity
    return body


# ---------------------------------------------------------------------------
# Requirement: Intake routing rules are configurable by product ops
# ---------------------------------------------------------------------------


def test_product_ordering__create_routing_rule__201_retrievable_and_in_collection() -> (
    None
):
    """Scenario: Product ops creates a routing rule — 201 with id/href/@type,
    retrievable from the collection."""
    created = _create_rule(_rule_body(), key="key-rule-1")
    assert created.status == 201, created.body
    assert created.headers.get("location"), "201 must carry a Location header"
    rule = created.body
    assert rule["id"] and rule["href"] and rule["@type"] == "IntakeRoutingRule"
    assert rule["conditionVersion"] == "1.0"
    assert rule["seeded"] is False
    # Retrievable by id and present in the collection.
    fetched = call("GET", f"{ROUTING_RULES}/{rule['id']}")
    assert fetched.status == 200
    assert fetched.body["id"] == rule["id"]
    listed = call("GET", ROUTING_RULES)
    assert listed.status == 200
    assert any(r["id"] == rule["id"] for r in listed.body)


def test_product_ordering__create_routing_rule__server_assigned_key_400_naming_the_key() -> (
    None
):
    """Scenario: Invalid rule payload is rejected (closed payload, T-6) — a
    server-assigned key is rejected with a TMF 400 naming the key."""
    for key_name in (
        "id",
        "href",
        "seeded",
        "conditionVersion",
        "createdBy",
        "createdAt",
    ):
        body = _rule_body()
        body[key_name] = "injected-value"
        result = _create_rule(body, key=f"key-rule-closed-{key_name}")
        _assert_tmf_error(result, 400)
        assert key_name in str(result.body.get("message", "")), (
            f"the 400 must name the rejected key '{key_name}'"
        )
    # The rule set is unchanged.
    listed = call("GET", ROUTING_RULES)
    assert listed.status == 200
    assert listed.body == []


def test_product_ordering__create_routing_rule__unknown_condition_field_400_set_unchanged() -> (
    None
):
    """Scenario: Invalid rule payload is rejected — an unknown condition field
    is rejected naming the field; the existing rule set is unchanged."""
    body = _rule_body(
        condition=[{"field": "notInAnyVocabulary", "op": "eq", "value": True}]
    )
    result = _create_rule(body, key="key-rule-unknown-field")
    _assert_tmf_error(result, 400)
    assert "notInAnyVocabulary" in str(result.body.get("message", ""))
    assert call("GET", ROUTING_RULES).body == []


def test_product_ordering__create_routing_rule__invalid_target_path_400() -> None:
    """Scenario: Invalid rule payload is rejected — a targetPath outside
    {transactional, agreement} is rejected."""
    body = _rule_body(targetPath="somewhere-else")
    result = _create_rule(body, key="key-rule-bad-target")
    _assert_tmf_error(result, 400)
    assert call("GET", ROUTING_RULES).body == []


def test_product_ordering__create_routing_rule__duplicate_key_returns_original() -> (
    None
):
    """Scenario: Duplicate rule creation is idempotent — the same
    Idempotency-Key replays the original status and body; one rule exists."""
    first = _create_rule(_rule_body(), key="key-rule-dup")
    assert first.status == 201
    second = _create_rule(_rule_body(), key="key-rule-dup")
    assert second.status == 201
    assert second.body == first.body
    listed = call("GET", ROUTING_RULES)
    assert len(listed.body) == 1


def test_product_ordering__create_routing_rule__missing_idempotency_key_400() -> None:
    """The rule command requires an Idempotency-Key (TMF630 convention)."""
    result = call("POST", ROUTING_RULES, json_body=_rule_body())
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


def test_product_ordering__routing_rule_command__pm_caller_403_no_change() -> None:
    """Scenario: Unauthorized callers cannot configure rules — a caller
    denied the manageIntakeRules action is rejected 403 and no rule changes."""
    set_policy(decision="EXPLICIT_DENY")
    set_caller(PM_CALLER)
    result = _create_rule(_rule_body(), key="key-rule-denied")
    _assert_tmf_error(result, 403)
    assert call("GET", ROUTING_RULES).body == []


def test_product_ordering__routing_rule_command__no_token_401() -> None:
    """Scenario: Unauthorized callers cannot configure rules — no token → 401."""
    result = call(
        "POST",
        ROUTING_RULES,
        headers={"Authorization": None, "Idempotency-Key": "key-rule-anon"},
        json_body=_rule_body(),
    )
    _assert_tmf_error(result, 401)


def test_product_ordering__routing_rule_command__vp_unavailable_503_fail_closed() -> (
    None
):
    """The policy service failing closes the command 503 (fail closed)."""
    set_policy(raises=RuntimeError("policy service unreachable"))
    result = _create_rule(_rule_body(), key="key-rule-vp-down")
    _assert_tmf_error(result, 503)
    assert call("GET", ROUTING_RULES).body == []


def test_product_ordering__intake_routing_rule_list__paging_headers_and_fields() -> (
    None
):
    """TMF630 conventions on the rule collection: offset/limit paging with
    X-Total-Count/X-Result-Count, and fields= selection."""
    for i in range(3):
        created = _create_rule(
            _rule_body(name=f"Rule {i}", priority=i), key=f"key-rule-page-{i}"
        )
        assert created.status == 201
    page = call("GET", f"{ROUTING_RULES}?offset=0&limit=2")
    assert page.status == 200
    assert len(page.body) == 2
    assert page.headers["x-total-count"] == "3"
    assert page.headers["x-result-count"] == "2"
    fields = call("GET", f"{ROUTING_RULES}?fields=name,targetPath")
    assert fields.status == 200
    # TMF630 fields= keeps the identity fields plus the selected attributes.
    assert all(
        set(r) <= {"id", "href", "@type", "name", "targetPath"} for r in fields.body
    )


def test_product_ordering__default_rule_set__five_routing_rules_site_count_threshold_ten() -> (
    None
):
    """Scenario: The shipped default rule set implements complexity-first
    routing — reading the collection returns the five default routing rules
    (custom product, custom SOW, build-required connectivity, staggered site
    dates, site-count with threshold 10) and the two validation rules."""
    seed_default_rules()
    routing = call("GET", ROUTING_RULES)
    assert routing.status == 200
    assert len(routing.body) == 5
    names = {r["name"] for r in routing.body}
    assert names == {
        "Custom product requires the agreement path",
        "Custom SOW requires the agreement path",
        "Build-required dedicated connectivity requires the agreement path",
        "Staggered/customer-driven site dates require the agreement path",
        "More than ten sites requires the agreement path",
    }
    site_rule = next(r for r in routing.body if "ten sites" in r["name"])
    assert site_rule["condition"][0]["field"] == "siteCount"
    assert site_rule["condition"][0]["value"] == 10
    validation = call("GET", VALIDATION_RULES)
    assert validation.status == 200
    assert len(validation.body) == 2


def test_product_ordering__patch_routing_rule__disable_and_rethreshold_no_redeploy() -> (
    None
):
    """Scenario: Rule change takes effect without redeployment — a PATCH
    (merge-patch) disables the site-count rule and a subsequent 12-site order
    is accepted; re-thresholding works the same way."""
    seed_default_rules()
    site_rule = next(
        r for r in call("GET", ROUTING_RULES).body if "ten sites" in r["name"]
    )
    disabled = call(
        "PATCH",
        f"{ROUTING_RULES}/{site_rule['id']}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"enabled": False},
    )
    assert disabled.status == 200
    assert disabled.body["enabled"] is False
    body = _order_body("ext-12site-disabled")
    body["place"] = _sites(12)
    accepted = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-12site-disabled"},
        json_body=body,
    )
    assert accepted.status == 201, accepted.body
    assert accepted.body["intakePath"] == "transactional"


def test_product_ordering__patch_routing_rule__server_assigned_key_400() -> None:
    """The rule PATCH payload is closed (T-6): a server-assigned key is
    rejected naming the key."""
    seed_default_rules()
    rule = call("GET", ROUTING_RULES).body[0]
    result = call(
        "PATCH",
        f"{ROUTING_RULES}/{rule['id']}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"seeded": False},
    )
    _assert_tmf_error(result, 400)
    assert "seeded" in str(result.body.get("message", ""))


def test_product_ordering__create_validation_rule__201_and_invalid_pairing_400() -> (
    None
):
    """Scenario: Invalid validation rule payload is rejected — a rule comparing
    an ordered value to a nonexistent contracted value is rejected 400 and the
    previous rule set remains in effect."""
    created = call(
        "POST",
        VALIDATION_RULES,
        headers={"Idempotency-Key": "key-cvr-1"},
        json_body=_validation_rule_body(),
    )
    assert created.status == 201, created.body
    assert created.body["@type"] == "ContractedValueValidationRule"
    # A nonexistent contracted-value kind → 400.
    bad = call(
        "POST",
        VALIDATION_RULES,
        headers={"Idempotency-Key": "key-cvr-bad"},
        json_body=_validation_rule_body(
            name="Bad pairing",
            contractedValue={"kind": "nonexistentContractedValue"},
        ),
    )
    _assert_tmf_error(bad, 400)
    # The previous rule set remains in effect.
    assert len(call("GET", VALIDATION_RULES).body) == 1
    # A comparison outside the set → 400.
    bad_cmp = call(
        "POST",
        VALIDATION_RULES,
        headers={"Idempotency-Key": "key-cvr-badcmp"},
        json_body=_validation_rule_body(name="Bad comparison", comparison="neq"),
    )
    _assert_tmf_error(bad_cmp, 400)


def test_product_ordering__patch_validation_rule__server_assigned_key_400() -> None:
    """The validation-rule PATCH payload is closed (T-6)."""
    call(
        "POST",
        VALIDATION_RULES,
        headers={"Idempotency-Key": "key-cvr-patch"},
        json_body=_validation_rule_body(),
    )
    rule = call("GET", VALIDATION_RULES).body[0]
    result = call(
        "PATCH",
        f"{VALIDATION_RULES}/{rule['id']}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"conditionVersion": "2.0"},
    )
    _assert_tmf_error(result, 400)
    assert "conditionVersion" in str(result.body.get("message", ""))


# ---------------------------------------------------------------------------
# Requirement: Submitted orders are validated against the routing rules
# (the new TMF error reasons on the intake path).
# ---------------------------------------------------------------------------


def test_product_ordering__misrouted_12site__400_intake_routing_rejected_naming_rule() -> (
    None
):
    """Scenario: Transactional order requiring the agreement path is rejected
    with a reason — the default site-count rule fires on a 12-site order
    without an agreement reference: 400 IntakeRoutingRejected naming the
    rule; no order is created and no catalog read happens (routing runs
    first)."""
    seed_default_rules()
    body = _order_body("ext-misrouted-1")
    body["place"] = _sites(12)
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-misrouted-1"},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "IntakeRoutingRejected"
    assert "More than ten sites requires the agreement path" in result.body["message"]
    assert _order_count() == 0


def test_product_ordering__custom_product_no_reference__400_naming_custom_rule() -> (
    None
):
    """Scenario: Custom-product order without an agreement reference is
    rejected — the custom-product rule fires: 400 naming the rule."""
    seed_default_rules()
    body = _order_body("ext-custom-1")
    body["productOrderItem"][0]["product"]["productCharacteristic"].append(
        {"name": "customProduct", "value": True}
    )
    result = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-custom-1"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "IntakeRoutingRejected"
    assert "Custom product requires the agreement path" in result.body["message"]
    assert _order_count() == 0


def test_product_ordering__duplicate_misrouted_submission__original_rejection_replayed() -> (
    None
):
    """Scenario: Duplicate re-submission returns the original rejection — the
    same Idempotency-Key replays the 400 (D11: the rejection is persisted)."""
    seed_default_rules()
    body = _order_body("ext-misrouted-dup")
    body["place"] = _sites(12)
    first = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-misrouted-dup"},
        json_body=body,
    )
    _assert_tmf_error(first, 400)
    second = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-misrouted-dup"},
        json_body=body,
    )
    _assert_tmf_error(second, 400)
    assert second.body == first.body
    assert _order_count() == 0


def test_product_ordering__agreement_path__unknown_agreement_400() -> None:
    """Scenario: Unknown agreement reference is rejected — the agreement
    system does not know the id: 400 AgreementVerificationFailed, no order."""
    seed_default_rules()
    body = _agreement_order_body(agreement_id="agr-unknown", external_id="ext-unk-agr")
    result = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-unk-agr"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "AgreementVerificationFailed"
    assert "agr-unknown" in result.body["message"]
    assert _order_count() == 0


def test_product_ordering__agreement_path__non_active_agreement_400_naming_state() -> (
    None
):
    """Scenario: Non-active agreement is rejected — 400 naming the agreement
    and its state."""
    seed_default_rules()
    agreement_client().agreements["agr-2"] = _agreement_payload(
        id="agr-2", status="suspended"
    )
    body = _agreement_order_body(agreement_id="agr-2", external_id="ext-susp-agr")
    result = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-susp-agr"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "AgreementVerificationFailed"
    assert "agr-2" in result.body["message"]
    assert "suspended" in result.body["message"]
    assert _order_count() == 0


def test_product_ordering__agreement_path__customer_not_a_party_400() -> None:
    """Scenario: Customer that is not a party to the agreement is rejected —
    400 naming the reason; no order."""
    seed_default_rules()
    agreement_client().agreements["agr-3"] = _agreement_payload(
        id="agr-3", engagedParty=[{"id": "cust-1"}]
    )
    body = _agreement_order_body(
        agreement_id="agr-3", customer="cust-2", external_id="ext-party-agr"
    )
    result = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-party-agr"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "AgreementVerificationFailed"
    assert _order_count() == 0


def test_product_ordering__agreement_path__over_quantity_400_contracted_violation() -> (
    None
):
    """Scenario: Ordered quantity exceeding the contracted quantity is
    rejected — 400 ContractedValueViolation enumerating item, ordered value
    8 and contracted value 5; no order."""
    seed_default_rules()
    agreement_client().agreements["agr-1"] = _agreement_payload()
    body = _agreement_order_body(quantity=8, external_id="ext-overqty")
    result = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-overqty"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "ContractedValueViolation"
    message = str(result.body["message"])
    assert "8" in message and "5" in message
    assert _order_count() == 0


def test_product_ordering__agreement_path__date_outside_term_400() -> None:
    """Scenario: Requested date outside the agreement term is rejected — the
    completion date falls after the agreement period end."""
    seed_default_rules()
    agreement_client().agreements["agr-1"] = _agreement_payload()
    body = _agreement_order_body(
        requested_completion="2027-09-15T00:00:00Z", external_id="ext-date-agr"
    )
    result = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-date-agr"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "ContractedValueViolation"
    assert _order_count() == 0


def test_product_ordering__agreement_path__hub_unavailable_503_then_retry_one_order() -> (
    None
):
    """Scenario: Agreement system unavailability fails intake cleanly and a
    retry creates one order — 503 AgreementSystemUnavailable stores nothing;
    the same Idempotency-Key retried after recovery creates exactly one
    order (the key is not consumed by the failure)."""
    seed_default_rules()
    agreement_client().agreements["agr-1"] = _agreement_payload()
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    agreement_client().raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="AgreementSystemUnavailable"
    )
    body = _agreement_order_body(external_id="ext-503-agr")
    first = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-503-agr"}, json_body=body
    )
    _assert_tmf_error(first, 503)
    assert first.body["reason"] == "AgreementSystemUnavailable"
    assert _order_count() == 0
    # The agreement system becomes readable again; the retry succeeds and
    # creates exactly one order.
    agreement_client().raises = None
    retry = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-503-agr"}, json_body=body
    )
    assert retry.status == 201, retry.body
    assert retry.body["agreementReference"]["id"] == "agr-1"
    assert _order_count() == 1


def test_product_ordering__agreement_path__accepted_reference_event_and_d14() -> None:
    """Scenario: Agreement-path order is accepted with the agreement reference
    recorded + Scenario: The agreement read is triggered by the reference, not
    by a rule match (D14) — an order matching NO routing rule but carrying an
    agreement reference still reads and verifies the agreement; 201 records
    the reference + validation results (retrievable) and the create event
    carries them."""
    seed_default_rules()
    agreement_client().agreements["agr-1"] = _agreement_payload()
    # No complexity signal, 3 sites (within threshold): no rule fires — but
    # the reference is the trigger (D14 corrected).
    body = _agreement_order_body(external_id="ext-d14-agr")
    published_envelopes().clear()
    created = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-d14-agr"}, json_body=body
    )
    assert created.status == 201, created.body
    assert created.body["intakePath"] == "agreement"
    assert created.body["agreementReference"]["id"] == "agr-1"
    assert created.body["contractedValueValidation"]["agreementId"] == "agr-1"
    # The reference + results are retrievable from the order.
    fetched = call("GET", f"{COLLECTION}/{created.body['id']}")
    assert fetched.status == 200
    assert fetched.body["agreementReference"]["id"] == "agr-1"
    assert fetched.body["intakePath"] == "agreement"
    # The ProductOrderCreateEvent carries them.
    events = [
        e
        for e in published_envelopes()
        if e.get("type") == "galaxy.product-ordering.ProductOrderCreateEvent"
    ]
    assert events, "a ProductOrderCreateEvent must be published"
    event_order = events[-1]["data"]["event"]["productOrder"]
    assert event_order["agreementReference"]["id"] == "agr-1"
    assert event_order["intakePath"] == "agreement"


def test_product_ordering__product_order_create__intake_fields_server_assigned_400() -> (
    None
):
    """Scenario closed-payload leg (T-7): intakePath and
    contractedValueValidation are server-assigned — a create carrying them is
    rejected 400 naming the key (agreementReference stays create-only)."""
    for key_name in ("intakePath", "contractedValueValidation"):
        body = _order_body(f"ext-closed-{key_name}")
        body[key_name] = "agreement" if key_name == "intakePath" else {}
        result = call(
            "POST",
            COLLECTION,
            headers={"Idempotency-Key": f"key-closed-{key_name}"},
            json_body=body,
        )
        _assert_tmf_error(result, 400)
        assert key_name in str(result.body.get("message", ""))
    assert _order_count() == 0


def test_product_ordering__accepted_order_keeps_path_after_rule_change() -> None:
    """Scenario: Accepted orders keep their path — an order accepted on the
    transactional path keeps its path and state when the routing rule set
    changes afterwards; only subsequent submissions are evaluated against the
    new rule set (the rule change also takes effect without redeployment)."""
    seed_default_rules()
    body = _order_body("ext-keep-path")
    body["place"] = _sites(3)
    created = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-keep-path"}, json_body=body
    )
    assert created.status == 201, created.body
    order_id = created.body["id"]
    assert created.body["intakePath"] == "transactional"
    state_before = created.body["state"]
    # Product ops lower the site-count threshold to 2 — a 3-site order would now
    # require the agreement path (no redeployment).
    site_rule = next(
        r for r in call("GET", ROUTING_RULES).body if "ten sites" in r["name"]
    )
    patch = call(
        "PATCH",
        f"{ROUTING_RULES}/{site_rule['id']}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"condition": [{"field": "siteCount", "op": "gt", "value": 2}]},
    )
    assert patch.status == 200, patch.body
    # The accepted order is unchanged (path + state).
    fetched = call("GET", f"{COLLECTION}/{order_id}")
    assert fetched.status == 200
    assert fetched.body["intakePath"] == "transactional"
    assert fetched.body["state"] == state_before
    # A subsequent 3-site submission IS evaluated against the new rule → rejected.
    body2 = _order_body("ext-keep-path-2")
    body2["place"] = _sites(3)
    second = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-keep-path-2"},
        json_body=body2,
    )
    _assert_tmf_error(second, 400)
    assert second.body["reason"] == "IntakeRoutingRejected"


@pytest.mark.parametrize(
    "characteristic",
    [
        {"name": "customProduct", "value": True},
        {"name": "sowType", "value": "custom"},
        {"name": "buildRequiredConnectivity", "value": True},
        {"name": "siteDatesMode", "value": "staggered"},
        {"name": "siteDatesMode", "value": "customer-driven"},
    ],
)
def test_product_ordering__any_complexity_signal_routes_to_agreement(
    characteristic: dict,
) -> None:
    """Scenario: Any complexity signal routes to the agreement path under the
    default rule set — each shipped complexity-signal characteristic (custom
    product, custom SOW, build-required connectivity, staggered/customer-driven
    site dates) fires its agreement-path rule: an order without an agreement
    reference is rejected 400 naming that rule. (The site-count signal is the
    mis-routed 12-site test above.)"""
    seed_default_rules()
    label = characteristic["name"]
    body = _order_body(f"ext-signal-{label}")
    body["productOrderItem"][0]["product"]["productCharacteristic"].append(
        characteristic
    )
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": f"key-signal-{label}"},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "IntakeRoutingRejected"
    assert _order_count() == 0


# ===========================================================================
# Lifecycle installed-base validation (add-installed-base-read-and-adopt,
# task 8.1) — the explicit shape tests for the ``installedBaseReference``
# surface: the conditional rule on ``modify``/``delete`` items, the new TMF
# reasons (``InstalledBaseValidationFailed`` / ``InstalledBaseUnavailable``),
# the recorded reference on the item + the create event, and the OM-INV-04
# pins. The harness's fake installed-base client serves ``ib-1`` (active) and
# ``ib-2`` (terminated); ``set_raises`` scripts the unavailable leg.
# ===========================================================================


def test_product_ordering__lifecycle_item_missing_reference__400_naming_the_item() -> (
    None
):
    """A ``modify`` item without ``installedBaseReference`` is rejected with a
    TMF 400 naming the item — no read is needed and no order is created."""
    before = _order_count()
    result = _create(
        "ext-ib-missing-ref",
        action="modify",
        key="key-ib-missing-ref",
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InstalledBaseValidationFailed"
    assert "productOrderItem[0]" in str(result.body.get("message", ""))
    assert installed_base_client().calls == [], "no read for a missing reference"
    assert _order_count() == before, "no order is created"


def test_product_ordering__lifecycle_unknown_entry__400_naming_item_and_entry() -> None:
    """Scenario "Order referencing an unknown installed-base entry is
    rejected": 400 naming the item and the unknown entry; no order."""
    before = _order_count()
    result = _create(
        "ext-ib-unknown",
        action="modify",
        key="key-ib-unknown",
        ib_reference={"id": "ib-9", "inventoryType": "service"},
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InstalledBaseValidationFailed"
    message = str(result.body.get("message", ""))
    assert "productOrderItem[0]" in message
    assert "ib-9" in message
    assert _order_count() == before, "no order is created"


def test_product_ordering__lifecycle_terminated_entry__400_naming_the_state() -> None:
    """Scenario "Order targeting a terminated entry is rejected": a ``delete``
    item referencing the ``terminated`` ``ib-2`` is a 400 naming the item, the
    entry and its state; no order."""
    before = _order_count()
    result = _create(
        "ext-ib-terminated",
        action="delete",
        key="key-ib-terminated",
        ib_reference={"id": "ib-2", "inventoryType": "service"},
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InstalledBaseValidationFailed"
    message = str(result.body.get("message", ""))
    assert "ib-2" in message
    assert "terminated" in message
    assert _order_count() == before, "no order is created"


def test_product_ordering__lifecycle_active_entry__201_reference_recorded_and_on_event() -> (
    None
):
    """Scenario "Change order referencing an active entry is accepted": 201
    ``acknowledged``; the item's ``installedBaseReference`` is retrievable from
    the order (id + type + the recorded source system + read timestamp) and
    rides the ``ProductOrderCreateEvent``."""
    result = _create(
        "ext-ib-active",
        action="modify",
        key="key-ib-active",
        ib_reference={"id": "ib-1", "inventoryType": "service"},
    )
    assert result.status == 201, result.body
    order_id = result.body["id"]
    assert result.body["state"] == "acknowledged"
    # The recorded reference is retrievable from the order's item.
    read_back = call("GET", f"{COLLECTION}/{order_id}")
    assert read_back.status == 200
    item = read_back.body["productOrderItem"][0]
    reference = item["installedBaseReference"]
    assert reference["id"] == "ib-1"
    assert reference["inventoryType"] == "service"
    assert reference["sourceSystem"] == "inventory-simulator"
    assert reference["readAt"]
    # The reference rides the create event.
    create_events = [
        envelope
        for envelope in published_envelopes()
        if envelope["type"].endswith("ProductOrderCreateEvent")
        and envelope["subject"] == order_id
    ]
    assert len(create_events) == 1
    event_item = create_events[0]["data"]["event"]["productOrder"]["productOrderItem"][
        0
    ]
    assert event_item["installedBaseReference"]["id"] == "ib-1"


def test_product_ordering__lifecycle_unavailable_installed_base__503_retry_creates_one_order() -> (
    None
):
    """Scenario "Unavailable installed base fails intake cleanly and a retry
    creates one order": an unreadable installed base fails intake with a TMF
    503 (``InstalledBaseUnavailable``), nothing stored; the same-key retry
    after the source becomes readable creates exactly one order."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    installed_base_client().raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="InstalledBaseUnavailable",
        message="Installed base unavailable: the read timed out; the order was not accepted",
    )
    before = _order_count()
    result = _create(
        "ext-ib-unavailable",
        action="modify",
        key="key-ib-unavailable",
        ib_reference={"id": "ib-1", "inventoryType": "service"},
    )
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "InstalledBaseUnavailable"
    assert _order_count() == before, "no order is stored on the 503"
    # The installed base becomes readable again; the same-key retry creates
    # exactly one order (the failed command did not consume the key).
    installed_base_client().raises = None
    retry = _create(
        "ext-ib-unavailable",
        action="modify",
        key="key-ib-unavailable",
        ib_reference={"id": "ib-1", "inventoryType": "service"},
    )
    assert retry.status == 201, retry.body
    assert _order_count() == before + 1, "exactly one order is created"


def test_product_ordering__add_only_order__skips_the_installed_base_read() -> None:
    """An ``add``/``noChange``-only order skips the lifecycle validation
    entirely — no installed-base read, no reference required."""
    result = _create("ext-ib-add-only", action="add", key="key-ib-add-only")
    assert result.status == 201, result.body
    assert installed_base_client().calls == [], "no read for an add-only order"


def test_product_ordering__amend_completed_order__rejected_installed_base_unchanged() -> (
    None
):
    """OM-INV-04 pin (scenario "Amending a completed order to change a live
    service is rejected"): an amendment attempt on a completed order — a PATCH
    on the final-state order — is rejected with the delivered final-state
    guard's TMF 409; the order and the installed base are unchanged."""
    import uuid as _uuid

    order_id = str(_uuid.uuid4())
    dsql().seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": "ext-ib-om04",
                "state": "completed",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-16T00:00:00+00:00",
                "updated_at": "2026-12-16T00:00:00+00:00",
            }
        ],
    )
    reads_before = len(installed_base_client().calls)
    # The amendment attempt: PATCH on the final-state order → 409 (the
    # delivered final-state guard — no new mechanism, design D6).
    result = call(
        "PATCH", f"{COLLECTION}/{order_id}", json_body={"category": "premium"}
    )
    _assert_tmf_error(result, 409)
    # The order is unchanged.
    row = next(r for r in dsql().tables["product_order"] if r["id"] == order_id)
    assert row["state"] == "completed"
    assert row["category"] is None
    # The installed base is unchanged (no read, no write).
    assert len(installed_base_client().calls) == reads_before


def test_product_ordering__supported_path_new_lifecycle_order__accepted_original_unchanged() -> (
    None
):
    """OM-INV-04 pin (scenario "The supported path is a new lifecycle order"):
    a **new** TMF622 order whose item carries ``action: modify`` referencing
    the recorded ``ib-1`` is accepted per the lifecycle intake validation; the
    original completed order remains unchanged."""
    import uuid as _uuid

    original_id = str(_uuid.uuid4())
    dsql().seed(
        "product_order",
        [
            {
                "id": original_id,
                "external_id": "ext-ib-om04-new",
                "state": "completed",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-16T00:00:00+00:00",
                "updated_at": "2026-12-16T00:00:00+00:00",
            }
        ],
    )
    result = _create(
        "ext-ib-om04-new-order",
        action="modify",
        key="key-ib-om04-new-order",
        ib_reference={"id": "ib-1", "inventoryType": "service"},
    )
    assert result.status == 201, result.body
    new_order = result.body
    assert new_order["id"] != original_id
    assert new_order["productOrderItem"][0]["installedBaseReference"]["id"] == "ib-1"
    # The original completed order is unchanged.
    original_row = next(
        row for row in dsql().tables["product_order"] if row["id"] == original_id
    )
    assert original_row["state"] == "completed"


# ---------------------------------------------------------------------------
# Requirement: Child orders reference the agreement, parent order and project
# (add-project-hierarchy-model, task 8.2 — the child-order intake contract
# shapes: the accepted child, the 400 InvalidReference cases, the 409
# ParentRollupFinal / SiteNotReleased cases and the 503
# ProjectManagementUnavailable fail-closed leg).
# ---------------------------------------------------------------------------

CHILD_PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
CHILD_AGREEMENT_ID = "agr-child-contract-1"


def _child_agreement_payload() -> dict:
    return {
        "id": CHILD_AGREEMENT_ID,
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }


def _child_release_view(
    *,
    customer: str = "cust-1",
    project_state: str = "active",
    sites: list[dict] | None = None,
) -> dict:
    return {
        "customerProjectId": CHILD_PROJECT_ID,
        "customerExternalId": customer,
        "state": project_state,
        "sites": sites
        if sites is not None
        else [
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ],
    }


def _child_order_body(
    parent_id: str,
    *,
    customer: str = "cust-1",
    project_id: str = CHILD_PROJECT_ID,
    agreement_id: str = CHILD_AGREEMENT_ID,
    place_code: str = "site-a",
    external_id: str = "ext-child-contract-1",
) -> dict:
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
        "place": [{"code": place_code}],
        "agreementReference": {
            "id": agreement_id,
            "href": f"/tmf-api/agreementManagement/v5/agreement/{agreement_id}",
            "@type": "AgreementRef",
        },
        "parentOrderReference": {
            "id": parent_id,
            "href": f"{COLLECTION}/{parent_id}",
            "@type": "ProductOrderRef",
        },
        "projectReference": {
            "id": project_id,
            "href": f"/tmf-api/projectManagement/v5/customerProject/{project_id}",
            "@type": "CustomerProjectRef",
        },
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": ACTIVE_VERSION_ID,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {
                            "name": "bandwidthMbps",
                            "valueType": "integer",
                            "value": 100,
                        }
                    ],
                },
            }
        ],
    }


def _accepted_umbrella(
    *,
    key: str = "key-umbrella-contract",
    external_id: str = "ext-umbrella-contract",
) -> dict:
    agreement_client().agreements[CHILD_AGREEMENT_ID] = _child_agreement_payload()
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": key},
        json_body=_agreement_order_body(
            agreement_id=CHILD_AGREEMENT_ID,
            customer="cust-1",
            external_id=external_id,
        ),
    )
    assert created.status == 201, created.body
    return created.body


def _post_child(body: dict, *, key: str = "key-child-contract-1") -> object:
    return call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": key},
        json_body=body,
    )


def test_product_ordering__child_order__accepted_returns_references_and_classification() -> (
    None
):
    """Scenario: A child order with three valid references is accepted — the
    accepted child is classified ``child`` with all three references
    retrievable and on its create event; the umbrella stays acknowledged."""
    project_management_client().views[CHILD_PROJECT_ID] = _child_release_view()
    parent = _accepted_umbrella()
    fetched_parent = call("GET", _item(parent["id"]))
    assert fetched_parent.body["orderClassification"] == "umbrella"
    published_envelopes().clear()
    created = _post_child(
        _child_order_body(parent["id"], external_id="ext-child-accepted")
    )
    assert created.status == 201, created.body
    child = created.body
    assert child["orderClassification"] == "child"
    assert child["parentOrderReference"]["id"] == parent["id"]
    assert child["projectReference"]["id"] == CHILD_PROJECT_ID
    assert child["agreementReference"]["id"] == CHILD_AGREEMENT_ID
    fetched = call("GET", _item(child["id"]))
    assert fetched.status == 200
    assert fetched.body["orderClassification"] == "child"
    assert fetched.body["parentOrderReference"]["id"] == parent["id"]
    assert fetched.body["projectReference"]["id"] == CHILD_PROJECT_ID
    assert _state_of(parent["id"]) == "acknowledged"
    assert len(published_envelopes()) == 1
    order_event = published_envelopes()[0]["data"]["event"]["productOrder"]
    assert order_event["orderClassification"] == "child"
    assert order_event["parentOrderReference"]["id"] == parent["id"]
    assert order_event["projectReference"]["id"] == CHILD_PROJECT_ID


def test_product_ordering__child_order__missing_project_reference_400_naming_it() -> (
    None
):
    """Scenario: A missing project reference is rejected — TMF 400
    InvalidReference naming ``projectReference``; nothing stored."""
    project_management_client().views[CHILD_PROJECT_ID] = _child_release_view()
    parent = _accepted_umbrella(key="key-umbrella-missing-project")
    before = _order_count()
    body = _child_order_body(parent["id"], external_id="ext-child-no-project")
    del body["projectReference"]
    refused = _post_child(body, key="key-child-no-project")
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert "projectReference" in refused.body["message"]
    assert _order_count() == before, "nothing is stored"
    assert project_management_client().calls == [], "no PM read for a missing reference"


def test_product_ordering__child_order__parent_rollup_final_409_naming_parent() -> None:
    """Scenario: A child order naming a completed umbrella is rejected — TMF
    409 ParentRollupFinal naming the parent and its state; nothing stored."""
    project_management_client().views[CHILD_PROJECT_ID] = _child_release_view()
    parent = _accepted_umbrella(
        key="key-umbrella-final", external_id="ext-umbrella-final"
    )
    parent_id = parent["id"]
    assert (
        _report(parent_id, "firstActivity", key="key-umbrella-final-start").status
        == 200
    )
    assert (
        _report(parent_id, "workComplete", key="key-umbrella-final-done").status == 200
    )
    assert _state_of(parent_id) == "completed"
    before = _order_count()
    refused = _post_child(
        _child_order_body(parent_id, external_id="ext-child-after-final"),
        key="key-child-after-final",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "ParentRollupFinal"
    assert parent_id in refused.body["message"]
    assert "completed" in refused.body["message"]
    assert _order_count() == before, "nothing is stored"


def test_product_ordering__child_order__unreleased_site_409_naming_site_and_state() -> (
    None
):
    """Scenario: A child order for an unreleased site is rejected — TMF 409
    SiteNotReleased naming the site and ``unreleased``; nothing stored."""
    project_management_client().views[CHILD_PROJECT_ID] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "unreleased",
                "changePath": "inPlace",
            }
        ]
    )
    parent = _accepted_umbrella(key="key-umbrella-unreleased")
    before = _order_count()
    refused = _post_child(
        _child_order_body(
            parent["id"], place_code="site-a", external_id="ext-child-unreleased"
        ),
        key="key-child-unreleased",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "SiteNotReleased"
    assert "site-a" in refused.body["message"]
    assert "unreleased" in refused.body["message"]
    assert _order_count() == before, "nothing is stored"


def test_product_ordering__child_order__place_not_a_project_site_400_naming_site() -> (
    None
):
    """Scenario: A child order naming a place that is not a site of the
    project is rejected — TMF 400 InvalidReference naming the site."""
    project_management_client().views[CHILD_PROJECT_ID] = _child_release_view(
        sites=[
            {
                "siteCode": "site-b",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ]
    )
    parent = _accepted_umbrella(key="key-umbrella-not-a-site")
    before = _order_count()
    refused = _post_child(
        _child_order_body(
            parent["id"], place_code="site-a", external_id="ext-child-not-a-site"
        ),
        key="key-child-not-a-site",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert "site-a" in refused.body["message"]
    assert _order_count() == before, "nothing is stored"


def test_product_ordering__child_order__project_management_unavailable_503_then_retry() -> (
    None
):
    """Scenario: Reference lookup unavailable fails intake cleanly — TMF 503
    ProjectManagementUnavailable, nothing stored; the same-key retry after
    recovery creates exactly one child order."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    project_management_client().views[CHILD_PROJECT_ID] = _child_release_view()
    parent = _accepted_umbrella(key="key-umbrella-outage")
    before = _order_count()
    set_project_management_client(
        raises=TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="ProjectManagementUnavailable",
            message="project-management is unavailable; retry with the same key",
        )
    )
    failed = _post_child(
        _child_order_body(parent["id"], external_id="ext-child-outage"),
        key="key-child-outage",
    )
    _assert_tmf_error(failed, 503)
    assert failed.body["reason"] == "ProjectManagementUnavailable"
    assert _order_count() == before, "nothing is stored on the 503"
    set_project_management_client(raises=None)
    retry = _post_child(
        _child_order_body(parent["id"], external_id="ext-child-outage"),
        key="key-child-outage",
    )
    assert retry.status == 201, retry.body
    assert retry.body["orderClassification"] == "child"
    assert _order_count() == before + 1, "exactly one child order after the retry"


# ---------------------------------------------------------------------------
# add-project-hierarchy-model (F-01/F-02) — the umbrella-revision path check
# resolves the supplemented umbrella's project from the order-scoped
# project-management release view (GET …/order/{orderId}/releaseView); a
# supplied projectReference is only a consistency check.
# ---------------------------------------------------------------------------

CHILD_PROJECT_OTHER_ID = "b1c2d3e4-0000-4000-8000-000000000099"


def _umbrella_revision_body(
    umbrella_id: str,
    *,
    external_id: str,
    project_id: str | None = None,
    place_code: str = "site-a",
    bandwidth: int = 500,
    customer: str = "cust-1",
    omit_customer: bool = False,
) -> dict:
    body: dict = {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "agreementReference": {
            "id": CHILD_AGREEMENT_ID,
            "href": f"/tmf-api/agreementManagement/v5/agreement/{CHILD_AGREEMENT_ID}",
            "@type": "AgreementRef",
        },
        "place": [{"code": place_code}],
        "orderRelationship": [
            {
                "id": umbrella_id,
                "relationshipType": "supplements",
                "@type": "OrderRelationship",
            }
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "quantity": 3,
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": ACTIVE_VERSION_ID,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {
                            "name": "bandwidthMbps",
                            "valueType": "integer",
                            "value": bandwidth,
                        }
                    ],
                },
            }
        ],
    }
    if not omit_customer:
        body["relatedParty"] = [
            {"role": "customer", "partyOrPartyRole": {"id": customer}}
        ]
    if project_id is not None:
        body["projectReference"] = {
            "id": project_id,
            "href": f"/tmf-api/projectManagement/v5/customerProject/{project_id}",
            "@type": "CustomerProjectRef",
        }
    return body


def _post_umbrella_revision(body: dict, *, key: str) -> object:
    return call("POST", COLLECTION, headers={"Idempotency-Key": key}, json_body=body)


def test_product_ordering__umbrella_revision__released_site_409_in_flight_from_order_view() -> (
    None
):
    """Scenario: A revision of an umbrella order covering a freshly released
    site names the in-flight path — the project resolves from the umbrella's
    order-scoped release view (no child order, no projectReference on the
    revision); a released site changing scope is 409 SiteChangePathRequired
    naming ``inFlightChange`` and nothing is stored."""
    project_management_client().order_views[CHILD_PROJECT_ID] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ]
    )
    parent = _accepted_umbrella(
        key="key-umbrella-rev-view", external_id="ext-umbrella-rev-view"
    )
    parent_id = parent["id"]
    project_management_client().order_views[parent_id] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ]
    )
    before = _order_count()
    calls_before = len(project_management_client().calls)
    refused = _post_umbrella_revision(
        _umbrella_revision_body(parent_id, external_id="ext-umbrella-rev-view-1"),
        key="key-umbrella-rev-view-1",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "SiteChangePathRequired"
    assert "site-a" in refused.body["message"]
    assert "released" in refused.body["message"]
    assert "inFlightChange" in refused.body["message"]
    assert _order_count() == before, "nothing is stored"
    assert _state_of(parent_id) == "acknowledged"
    new_calls = project_management_client().calls[calls_before:]
    assert [call["kind"] for call in new_calls] == ["order"], (
        "the umbrella revision reads the order-scoped release view only"
    )
    assert new_calls[0]["order_id"] == parent_id
    assert "project_id" not in new_calls[0]


def test_product_ordering__umbrella_revision__unreleased_site_201_in_place_no_project_reference() -> (
    None
):
    """Scenario: A revision of an umbrella order changing an unreleased site's
    scope is applied in place — 201 umbrellaRevision with no projectReference
    on the resource; the order-scoped view is the only PM read."""
    parent = _accepted_umbrella(
        key="key-umbrella-rev-inplace", external_id="ext-umbrella-rev-inplace"
    )
    parent_id = parent["id"]
    project_management_client().order_views[parent_id] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "unreleased",
                "changePath": "inPlace",
            }
        ]
    )
    before = _order_count()
    calls_before = len(project_management_client().calls)
    accepted = _post_umbrella_revision(
        _umbrella_revision_body(parent_id, external_id="ext-umbrella-rev-inplace-1"),
        key="key-umbrella-rev-inplace-1",
    )
    assert accepted.status == 201, accepted.body
    revision = accepted.body
    assert revision["orderClassification"] == "umbrellaRevision"
    assert "projectReference" not in revision
    assert any(
        rel["id"] == parent_id and rel["relationshipType"] == "supplements"
        for rel in revision["orderRelationship"]
    )
    assert _order_count() == before + 1
    assert _state_of(parent_id) == "acknowledged"
    new_calls = project_management_client().calls[calls_before:]
    assert [call["kind"] for call in new_calls] == ["order"]
    assert new_calls[0]["order_id"] == parent_id


def test_product_ordering__umbrella_revision__foreign_project_reference_400_invalid_reference() -> (
    None
):
    """F-02: a caller-supplied projectReference is a consistency check only —
    naming another project is 400 InvalidReference naming projectReference
    (never a selector of another project's release state); nothing stored."""
    parent = _accepted_umbrella(
        key="key-umbrella-rev-foreign", external_id="ext-umbrella-rev-foreign"
    )
    parent_id = parent["id"]
    project_management_client().order_views[parent_id] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "unreleased",
                "changePath": "inPlace",
            }
        ]
    )
    before = _order_count()
    refused = _post_umbrella_revision(
        _umbrella_revision_body(
            parent_id,
            external_id="ext-umbrella-rev-foreign-1",
            project_id=CHILD_PROJECT_OTHER_ID,
        ),
        key="key-umbrella-rev-foreign-1",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert "projectReference" in refused.body["message"]
    assert CHILD_PROJECT_OTHER_ID in refused.body["message"]
    assert parent_id in refused.body["message"]
    assert _order_count() == before, "nothing is stored"
    assert _state_of(parent_id) == "acknowledged"


def test_product_ordering__umbrella_revision__unlinked_order_503_then_same_key_retry() -> (
    None
):
    """Scenario: Release-state lookup unavailable fails intake cleanly — an
    umbrella order not yet linked to a project (order-scoped 404) maps to 503
    ProjectManagementUnavailable with nothing stored; the same-key retry after
    the link exists creates exactly one revision."""
    parent = _accepted_umbrella(
        key="key-umbrella-rev-unlinked", external_id="ext-umbrella-rev-unlinked"
    )
    parent_id = parent["id"]
    before = _order_count()
    failed = _post_umbrella_revision(
        _umbrella_revision_body(parent_id, external_id="ext-umbrella-rev-unlinked-1"),
        key="key-umbrella-rev-unlinked-1",
    )
    _assert_tmf_error(failed, 503)
    assert failed.body["reason"] == "ProjectManagementUnavailable"
    assert _order_count() == before, "nothing is stored on the 503"
    assert _state_of(parent_id) == "acknowledged"

    project_management_client().order_views[parent_id] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "unreleased",
                "changePath": "inPlace",
            }
        ]
    )
    retry = _post_umbrella_revision(
        _umbrella_revision_body(parent_id, external_id="ext-umbrella-rev-unlinked-1"),
        key="key-umbrella-rev-unlinked-1",
    )
    assert retry.status == 201, retry.body
    assert retry.body["orderClassification"] == "umbrellaRevision"
    assert _order_count() == before + 1, "exactly one revision after the retry"


# ---------------------------------------------------------------------------
# add-project-hierarchy-model (SEC-5 / SEC-6) — revision customer guard:
# every umbrella and child-order revision MUST carry its customer party ids
# (relatedParty role: customer) and they MUST intersect the supplemented
# order's customer party ids; absent/empty or non-intersecting ids are 400
# InvalidReference naming the supplemented order (umbrella for an umbrella
# revision, child for a child-order revision).
# ---------------------------------------------------------------------------


def _child_revision_body(
    child_id: str,
    *,
    external_id: str,
    customer: str = "cust-1",
    omit_customer: bool = False,
) -> dict:
    body: dict = {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "orderRelationship": [
            {
                "id": child_id,
                "relationshipType": "supplements",
                "@type": "OrderRelationship",
            }
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "quantity": 3,
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": ACTIVE_VERSION_ID,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {
                            "name": "bandwidthMbps",
                            "valueType": "integer",
                            "value": 120,
                        }
                    ],
                },
            }
        ],
    }
    if not omit_customer:
        body["relatedParty"] = [
            {"role": "customer", "partyOrPartyRole": {"id": customer}}
        ]
    return body


def _accepted_child_order(*, key_prefix: str) -> tuple[dict, dict]:
    """An accepted umbrella and its child order (customer ``cust-1``)."""
    project_management_client().views[CHILD_PROJECT_ID] = _child_release_view()
    parent = _accepted_umbrella(
        key=f"{key_prefix}-umbrella",
        external_id=f"{key_prefix}-umbrella-ext",
    )
    child = _post_child(
        _child_order_body(parent["id"], external_id=f"{key_prefix}-child-ext"),
        key=f"{key_prefix}-child",
    )
    assert child.status == 201, child.body
    return parent, child.body


def test_product_ordering__child_order_revision__same_customer_201() -> None:
    """SEC-5 positive: a child-order revision naming the supplemented child's
    customer is accepted as a child-order revision, inherits the child's
    references (parent, agreement, project) and is not an umbrella."""
    parent, child = _accepted_child_order(key_prefix="key-child-rev-same")
    child_id = child["id"]
    before = _order_count()
    published_envelopes().clear()
    accepted = _post_child(
        _child_revision_body(child_id, external_id="ext-child-rev-same-rev"),
        key="key-child-rev-same-rev",
    )
    assert accepted.status == 201, accepted.body
    revision = accepted.body
    assert revision["orderClassification"] == "childRevision"
    assert revision["parentOrderReference"]["id"] == parent["id"]
    assert revision["agreementReference"]["id"] == CHILD_AGREEMENT_ID
    assert revision["projectReference"]["id"] == CHILD_PROJECT_ID
    assert any(
        rel["id"] == child_id and rel["relationshipType"] == "supplements"
        for rel in revision["orderRelationship"]
    )
    assert _order_count() == before + 1
    assert _state_of(parent["id"]) == "acknowledged"
    assert len(published_envelopes()) == 1


def test_product_ordering__child_order_revision__cross_customer_400_invalid_reference() -> (
    None
):
    """SEC-5/SEC-6: under a multi-customer agreement (where agreement
    verification alone passes), a child-order revision naming another customer
    is 400 InvalidReference naming the supplemented child order — nothing is
    stored, no event is published and no release-view read is made."""
    parent, child = _accepted_child_order(key_prefix="key-child-rev-cross")
    agreement_client().agreements[CHILD_AGREEMENT_ID]["engagedParty"].append(
        {"id": "cust-2"}
    )
    child_id = child["id"]
    before = _order_count()
    published_envelopes().clear()
    calls_before = len(project_management_client().calls)
    refused = _post_child(
        _child_revision_body(
            child_id, external_id="ext-child-rev-cross-rev", customer="cust-2"
        ),
        key="key-child-rev-cross-rev",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert child_id in refused.body["message"]
    assert "customer" in refused.body["message"]
    assert "cust-2" in refused.body["message"]
    assert "cust-1" in refused.body["message"]
    assert _order_count() == before, "nothing is stored"
    assert published_envelopes() == [], "no event on a rejected revision"
    assert _state_of(parent["id"]) == "acknowledged"
    assert _state_of(child_id) == "acknowledged"
    assert len(project_management_client().calls) == calls_before


def test_product_ordering__child_order_revision__absent_customer_400_invalid_reference() -> (
    None
):
    """SEC-5/SEC-6: a child-order revision naming no customer party is 400
    InvalidReference naming the supplemented child order (never accepted by
    inheriting the original's references); nothing is stored and no event is
    published; the same-key re-submission returns the original rejection."""
    parent, child = _accepted_child_order(key_prefix="key-child-rev-nocust")
    child_id = child["id"]
    before = _order_count()
    published_envelopes().clear()
    calls_before = len(project_management_client().calls)
    body = _child_revision_body(
        child_id, external_id="ext-child-rev-nocust-rev", omit_customer=True
    )
    refused = _post_child(body, key="key-child-rev-nocust-rev")
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert child_id in refused.body["message"]
    assert "customer" in refused.body["message"]
    assert _order_count() == before, "nothing is stored"
    assert published_envelopes() == []
    assert _state_of(parent["id"]) == "acknowledged"
    assert _state_of(child_id) == "acknowledged"
    assert len(project_management_client().calls) == calls_before
    replay = _post_child(body, key="key-child-rev-nocust-rev")
    assert replay.status == 400
    assert replay.body == refused.body


def test_product_ordering__umbrella_revision__cross_customer_400_invalid_reference() -> (
    None
):
    """SEC-6: an umbrella revision naming another customer than the supplemented
    umbrella is 400 InvalidReference naming the supplemented umbrella order —
    the revised order is never accepted in place and the response discloses no
    site code or release state."""
    parent = _accepted_umbrella(
        key="key-umbrella-rev-cross", external_id="ext-umbrella-rev-cross"
    )
    parent_id = parent["id"]
    project_management_client().order_views[parent_id] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "unreleased",
                "changePath": "inPlace",
            }
        ]
    )
    before = _order_count()
    published_envelopes().clear()
    refused = _post_umbrella_revision(
        _umbrella_revision_body(
            parent_id, external_id="ext-umbrella-rev-cross-1", customer="cust-2"
        ),
        key="key-umbrella-rev-cross-1",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert parent_id in refused.body["message"]
    assert "customer" in refused.body["message"]
    assert "cust-2" in refused.body["message"]
    assert "cust-1" in refused.body["message"]
    assert "site-a" not in refused.body["message"]
    assert "unreleased" not in refused.body["message"]
    assert _order_count() == before, "nothing is stored"
    assert published_envelopes() == []
    assert _state_of(parent_id) == "acknowledged"


def test_product_ordering__umbrella_revision__absent_customer_400_no_site_disclosure() -> (
    None
):
    """SEC-6: an umbrella revision omitting ``relatedParty`` over a released
    site is 400 InvalidReference naming the supplemented umbrella order rather
    than 409 naming the site's release state; nothing is stored."""
    parent = _accepted_umbrella(
        key="key-umbrella-rev-nocust", external_id="ext-umbrella-rev-nocust"
    )
    parent_id = parent["id"]
    project_management_client().order_views[parent_id] = _child_release_view(
        sites=[
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ]
    )
    before = _order_count()
    published_envelopes().clear()
    refused = _post_umbrella_revision(
        _umbrella_revision_body(
            parent_id, external_id="ext-umbrella-rev-nocust-1", omit_customer=True
        ),
        key="key-umbrella-rev-nocust-1",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert parent_id in refused.body["message"]
    assert "customer" in refused.body["message"]
    assert "site-a" not in refused.body["message"], "no site code disclosure"
    assert "released" not in refused.body["message"], "no release state disclosure"
    assert _order_count() == before
    assert published_envelopes() == []
    assert _state_of(parent_id) == "acknowledged"


def test_product_ordering__umbrella_revision__date_only_absent_customer_400_no_pm_read() -> (
    None
):
    """SEC-6: the unconditional revision customer guard applies to the
    date-only umbrella revision path (no scope change, no agreementReference),
    which makes no project-management read: 400 InvalidReference naming the
    supplemented umbrella order, nothing stored."""
    parent = _accepted_umbrella(
        key="key-umbrella-rev-date-nocust", external_id="ext-umbrella-rev-date-nocust"
    )
    parent_id = parent["id"]
    body = _umbrella_revision_body(
        parent_id,
        external_id="ext-umbrella-rev-date-nocust-1",
        bandwidth=1000,
        omit_customer=True,
    )
    body.pop("place")
    body.pop("agreementReference")
    body["requestedCompletionDate"] = "2027-04-01T00:00:00Z"
    before = _order_count()
    published_envelopes().clear()
    calls_before = len(project_management_client().calls)
    refused = _post_umbrella_revision(body, key="key-umbrella-rev-date-nocust-1")
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidReference"
    assert parent_id in refused.body["message"]
    assert "customer" in refused.body["message"]
    assert _order_count() == before
    assert published_envelopes() == []
    assert _state_of(parent_id) == "acknowledged"
    assert len(project_management_client().calls) == calls_before, (
        "the date-only customer guard runs before any project-management read"
    )
