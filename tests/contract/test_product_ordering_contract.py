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

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from product_ordering_wsgi import (
    ACTIVE_VERSION_ID,
    DRAFT_VERSION_ID,
    app,
    call,
    dsql,
    idempotency_table_env,
    published_envelopes,
    reset_harness,
    set_catalog,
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
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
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


def _order_body(external_id: str, *, spec_id: str = ACTIVE_VERSION_ID, bandwidth: int = 1000) -> dict:
    """A valid create payload citing the fake catalog's active version."""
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
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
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
        ],
    }


def _create(external_id: str, *, key: str | None = None, **body_kwargs) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST", COLLECTION, headers=headers, json_body=_order_body(external_id, **body_kwargs)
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
    result = _create("ext-unknown-version", spec_id="ps-does-not-exist", key="key-unknown-version")
    _assert_tmf_error(result, 400)
    assert "productOrderItem[0]" in result.body["message"], "the message names the item"
    assert "ps-does-not-exist" in result.body["message"], "the message names the version"
    assert _order_count() == before, "no order is created"


def test_product_ordering__invalid_characteristic__400_whole_order_rejected() -> None:
    """Scenario: Invalid characteristic rejects the whole order."""
    before = _order_count()
    # bandwidthMbps is constrained to [10, 1000] by the fake catalog version.
    result = _create("ext-bad-char", bandwidth=5000, key="key-bad-char")
    _assert_tmf_error(result, 400)
    assert "productOrderItem[0]" in result.body["message"], "the message names the item"
    assert "bandwidthMbps" in result.body["message"], "the message names the characteristic"
    assert _order_count() == before, "no order is created"


def test_product_ordering__non_active_version__400_naming_state_nothing_stored() -> None:
    """Scenario: Order citing a non-active version is rejected."""
    before = _order_count()
    result = _create("ext-draft-version", spec_id=DRAFT_VERSION_ID, key="key-draft-version")
    _assert_tmf_error(result, 400)
    assert "productOrderItem[0]" in result.body["message"], "the message names the item"
    assert "draft" in result.body["message"], "the message names the version's state"
    assert _order_count() == before, "no order is created"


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
        envelopes[0]["type"]
        == "galaxy.product-ordering.ProductOrderStateChangeEvent"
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
    assert (
        cancel.headers.get("x-productorderstate") == "pendingCancellation"
    ), "the order's new state is reported in the header"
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


def test_product_ordering__immediate_cancel__acknowledged_to_cancelled_events() -> (
    None
):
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


def test_product_ordering__cancellation_waits__pending_cancellation_persists() -> (
    None
):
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
                {"id": original_id, "relationshipType": "supplements", "@type": "OrderRelationship"}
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


def _assert_order_scoped_envelope(envelope: dict, order_id: str, event_type: str) -> None:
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
    body = _order_body("ext-create-closed", )
    body["state"] = "completed"
    refused = call(
        "POST", COLLECTION, headers={"Idempotency-Key": "key-create-closed"}, json_body=body
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    assert _order_count() == 0, "nothing is stored"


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
    assert body["id"] and body["href"] and body["@type"] == "ProductOrderItemRelationship"
    assert body["relationshipType"] == "bundles"
    # Readable from both items (the filter matches from either side).
    from_side_1 = call("GET", f"{_item(order_id)}/productOrderItemRelationship?productOrderItemId=1")
    from_side_2 = call("GET", f"{_item(order_id)}/productOrderItemRelationship?productOrderItemId=2")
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
    """Scenario: Caller without order-intake authorization is forbidden."""
    from product_ordering_wsgi import PM_CALLER

    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    before = _order_count()
    result = _create("ext-denied", key="key-denied")
    _assert_tmf_error(result, 403)
    assert _order_count() == before, "no order is created"


def test_product_ordering__authorized_machine_caller__201() -> None:
    """Scenario: Authorized machine caller is accepted."""
    from product_ordering_wsgi import CPQ_M2M_CALLER

    set_caller(CPQ_M2M_CALLER)
    created = _create("ext-machine", key="key-machine")
    assert created.status == 201
    assert created.body["state"] == "acknowledged"


def test_product_ordering__policy_unavailable__fails_closed_503() -> None:
    """A command with the policy service unavailable fails closed (503)."""
    before = _order_count()
    set_policy(raises=RuntimeError("VP timeout"))
    result = _create("ext-vp-outage", key="key-vp-outage")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"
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