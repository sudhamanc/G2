"""Contract test: the service-ordering API vs contracts/openapi/service-ordering.yaml.

Task 8.1 of add-service-ordering. Schemathesis drives the real
``service_ordering.router.handler`` (via the WSGI adapter in
``service_ordering_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``ServiceOrder`` / ``ServiceOrderCollection`` /
``CancelServiceOrder`` / ``DecompositionRun`` resource schemas, the TMF630
conventions (``offset``/``limit`` paging with ``X-Total-Count`` /
``X-Result-Count``, ``fields=`` selection, ``application/merge-patch+json``,
``Idempotency-Key`` on the commands that require it) and the closed
decomposition/report/cancel/PATCH payloads (``additionalProperties: false``
— T-5/T-6).

The harness runs a **healthy order-operations** configuration (see
``service_ordering_wsgi.py``): a verified orderOperations caller is injected
in place of JWT verification and the policy client returns ``ALLOW`` by
default. The paths that are therefore **unreachable in this harness** — and
covered by the unit suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/service-ordering/tests/test_router.py``
  (``test_missing_token_is_401_tmf_shape_no_state_change``) covers the router
  wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the audit behaviour is covered by
  ``packages/py-common/tests/test_policy.py`` and
  ``services/service-ordering/tests/test_router.py``;
- **503** (product order / catalog unavailable): the explicit shape tests
  below script the client fakes (``set_product_orders`` / ``set_catalog``)
  and assert the 503-then-retry leg; the mapping rules are covered by
  ``services/service-ordering/tests/test_clients.py``.

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/
503), the closed decomposition/report/cancel/PATCH payloads (T-5/T-6
mass-assignment keys → 400 naming the key), the required ``Idempotency-Key``
(``MissingIdempotencyKey``), the paging headers, ``fields=``, the state
machine, the decomposition flows (create/revision/failure/state-gate), the
cancellation flows (immediate/pending/PONR-blocked) and the event envelope
invariants. Each maps to a spec-delta scenario or a threat-model mitigation
(see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_service_ordering_contract.py -q

After the dev deployment (task 10.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/service-ordering.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-ServiceOrdering"]["ApiEndpoint"])')" \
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
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)
from service_ordering_wsgi import (
    ACTIVE_PSV_ID,
    FULFILLABLE_SPEC_ID,
    M2M_CALLER,
    NON_FULFILLABLE_SPEC_ID,
    ORDER_OPERATIONS_CALLER,
    PM_CALLER,
    app,
    call,
    catalog,
    clear_policy,
    dsql,
    evaluation_result,
    idempotency_table_env,
    matched_results,
    product_order,
    product_orders,
    published_envelopes,
    reset_harness,
    set_caller,
    set_catalog,
    set_policy,
    set_product_orders,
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

BASE = "/tmf-api/serviceOrderingManagement/v5"
COLLECTION = f"{BASE}/serviceOrder"
DECOMPOSITION = f"{BASE}/decomposition"
CANCEL_COLLECTION = f"{BASE}/cancelServiceOrder"

#: A product order id the fake product-order client serves (a UUID — the
#: contract's running example).
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"
#: A second product order (the "same order data" and filter legs).
PO_ID_2 = "a1b2c3d4-0000-4000-8000-000000000002"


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

    Every decomposition/report/cancel command carries the contract-required
    ``Idempotency-Key`` header, so the idempotency gateway persists its records
    here. The table name is module-private (``galaxy-idempotency-so-contract``,
    the harness constant) and isolated from the other harnesses'; the env var
    is restored on teardown so the other contract modules keep their own
    configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-so-contract",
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


# The harness serves the contract at /openapi.json (see service_ordering_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(service_ordering=schema)
def test_service_ordering_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``ServiceOrder``, ``ServiceOrderCollection``, ``CancelServiceOrder``,
    ``DecompositionRun``) on success responses — including the paging headers
    (``X-Total-Count`` / ``X-Result-Count``), the ``Location`` header on
    create, the ``X-ServiceOrderState`` header on cancellation and the closed
    decomposition/report/cancel/PATCH payloads (``additionalProperties:
    false`` — T-5/T-6: a generated unknown key must be answered with a
    declared status, never silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/service-ordering/tests/test_router.py``).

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
    references no seeded service order, and the handler correctly answers a
    TMF 404; (2) ``fields=`` is a free-form string whose allow-list the
    handler enforces (an unknown attribute is a correct 400); (3) the
    decomposition command is domain-validated — a schema-valid body can still
    cite a product order that does not exist (the fake inventory is empty),
    which the handler correctly rejects. The referential and domain
    validation is covered by the explicit tests below and
    ``services/service-ordering/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# ===========================================================================
# Explicit shape tests — the deterministic cases the generated suite cannot
# guarantee (every error status, T-5/T-6, idempotency, paging, fields=, the
# state machine, decomposition, cancellation, events). Each maps to a
# spec-delta scenario or a threat-model mitigation (see factory/test-report.md).
# ===========================================================================


def _assert_tmf_error(result, status: int) -> None:
    """The TMF ``Error`` shape: declared status, non-empty ``code``/``reason``."""
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _register_order(
    order_id: str = PO_ID,
    *,
    state: str = "acknowledged",
    places: list[dict] | None = None,
    order_relationship: list[dict] | None = None,
) -> str:
    """Register one product order in the fake product-order client."""
    product_orders().orders[order_id] = product_order(
        order_id,
        state=state,
        places=places,
        order_relationship=order_relationship,
    )
    return order_id


def _decompose(
    order_id: str = PO_ID, *, key: str | None = None, **body_extra
) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    body = {"productOrderId": order_id, **body_extra}
    return call("POST", DECOMPOSITION, headers=headers, json_body=body)


def _report(order_id: str, signal: str, *, key: str | None = None, **extra) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST",
        f"{_item(order_id)}/fulfillmentStatusReport",
        headers=headers,
        json_body={"signal": signal, **extra},
    )


def _hold(order_id: str, *, key: str | None = None) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    return call("POST", f"{_item(order_id)}/hold", headers=headers)


def _unhold(order_id: str, *, key: str | None = None) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    return call("POST", f"{_item(order_id)}/unhold", headers=headers)


def _cancel(order_id: str, *, key: str | None = None, **body_extra) -> object:
    headers = {"Idempotency-Key": key} if key else {}
    body = {
        "@type": "CancelServiceOrder",
        "serviceOrder": {"@type": "ServiceOrderRef", "id": order_id},
        "cancellationReason": "Customer withdrew the request",
        **body_extra,
    }
    return call("POST", CANCEL_COLLECTION, headers=headers, json_body=body)


def _service_order_count() -> int:
    result = call("GET", COLLECTION)
    assert result.status == 200
    return int(result.headers["x-total-count"])


def _outbox_rows() -> list[dict]:
    return dsql().tables.get("service_ordering_outbox", [])


def _clear_outbox() -> None:
    dsql().tables["service_ordering_outbox"] = []


def _state_of(order_id: str) -> str:
    result = call("GET", _item(order_id))
    assert result.status == 200
    return str(result.body["state"])


def _decompose_and_read(order_id: str = PO_ID, *, key: str = "k-decompose") -> dict:
    """Decompose one registered order and return the created resource."""
    _register_order(order_id)
    created = _decompose(order_id, key=key)
    assert created.status == 201, created.body
    return created.body


# ---------------------------------------------------------------------------
# Requirement: Product orders are decomposed into service orders
# ---------------------------------------------------------------------------


def test_service_ordering__decomposition__produces_traceable_service_orders() -> None:
    """Scenario: Decomposition produces traceable service orders."""
    _register_order()
    created = _decompose(key="key-traceable")
    assert created.status == 201
    assert created.headers.get("location"), "201 must carry a Location header"
    body = created.body
    assert body["id"] and body["href"] and body["@type"] == "ServiceOrder"
    assert body["state"] == "acknowledged"
    assert body["relatedEntity"][0]["id"] == PO_ID
    item = body["serviceOrderItem"][0]
    # The item records the source product order item id and the rule version.
    assert item["productOrderItemId"] == "1"
    assert item["decompositionRuleVersionId"]
    assert item["decompositionRuleVersionNumber"] == 1
    assert item["service"]["serviceSpecification"]["id"] == FULFILLABLE_SPEC_ID
    # The order is retrievable by id.
    read = call("GET", _item(body["id"]))
    assert read.status == 200
    assert read.body["id"] == body["id"]


def test_service_ordering__multi_site__decomposes_per_site() -> None:
    """Scenario: Multi-site order decomposes per site."""
    _register_order(
        places=[
            {"id": "site-a", "name": "Site A"},
            {"id": "site-b", "name": "Site B"},
            {"id": "site-c", "name": "Site C"},
        ]
    )
    catalog().evaluations[ACTIVE_PSV_ID] = evaluation_result(
        "MATCHED",
        results=matched_results(
            FULFILLABLE_SPEC_ID,
            role="CFS",
            multiplicity="perSite",
            sites=["site-a", "site-b", "site-c"],
        )
        + matched_results(
            "5a1c2d3e-0000-4000-8000-000000000002",
            role="RFS",
            multiplicity="perItem",
        ),
    )
    catalog().specifications["5a1c2d3e-0000-4000-8000-000000000002"] = {
        "id": "5a1c2d3e-0000-4000-8000-000000000002",
        "name": "RFS_OTT_SECURITY",
        "lifecycleStatus": "active",
        "fulfillable": True,
    }
    created = _decompose(key="key-multisite")
    assert created.status == 201
    items = created.body["serviceOrderItem"]
    cfs_items = [
        item
        for item in items
        if item["service"]["serviceSpecification"]["id"] == FULFILLABLE_SPEC_ID
    ]
    rfs_items = [item for item in items if item not in cfs_items]
    # Three per-site CFS items (one per site) + one per-item RFS item.
    assert len(cfs_items) == 3
    assert len(rfs_items) == 1
    sites = {
        item["service"]["place"][0]["id"]
        for item in cfs_items
        if item["service"].get("place")
    }
    assert sites == {"site-a", "site-b", "site-c"}


def test_service_ordering__mapped_characteristics__carried_onto_items() -> None:
    """Scenario: Mapped characteristics are carried onto the service order
    items."""
    _register_order()
    catalog().evaluations[ACTIVE_PSV_ID] = evaluation_result(
        "MATCHED",
        results=matched_results(
            FULFILLABLE_SPEC_ID, characteristics={"bandwidthMbps": 500}
        ),
    )
    created = _decompose(key="key-characteristics")
    assert created.status == 201
    chars = created.body["serviceOrderItem"][0]["service"]["serviceCharacteristic"]
    assert {"name": "bandwidthMbps", "value": 500} in chars


def test_service_ordering__same_order_data__decomposes_identically() -> None:
    """Scenario: Same order data decomposes identically."""
    _register_order(PO_ID)
    _register_order(PO_ID_2)
    first = _decompose(PO_ID, key="key-identical-1")
    second = _decompose(PO_ID_2, key="key-identical-2")
    assert first.status == 201 and second.status == 201
    first_items = first.body["serviceOrderItem"]
    second_items = second.body["serviceOrderItem"]
    assert len(first_items) == len(second_items)
    for a, b in zip(first_items, second_items):
        assert a["productOrderItemId"] == b["productOrderItemId"]
        assert (
            a["service"]["serviceSpecification"]["id"]
            == b["service"]["serviceSpecification"]["id"]
        )
        assert a["decompositionRuleVersionId"] == b["decompositionRuleVersionId"]
        assert (
            a["decompositionRuleVersionNumber"] == b["decompositionRuleVersionNumber"]
        )


# ---------------------------------------------------------------------------
# Requirement: Decomposition is idempotent under redelivery
# ---------------------------------------------------------------------------


def test_service_ordering__sync_trigger__returns_original_result() -> None:
    """Scenario: Sync trigger returns the original result."""
    _register_order()
    first = _decompose(key="key-idempotent-1")
    assert first.status == 201
    original_id = first.body["id"]
    # A different Idempotency-Key, the same product order: the cross-entry
    # UNIQUE(product_order_id) guard resolves to the original run.
    replay = _decompose(key="key-idempotent-2")
    assert replay.status == 201, "the original result is returned"
    assert replay.body["id"] == original_id, "the same service order id"
    assert _service_order_count() == 1, "no second set of service orders"


def test_service_ordering__decomposition__missing_idempotency_key_400() -> None:
    """A decomposition command without its required Idempotency-Key is a
    400 (MissingIdempotencyKey)."""
    _register_order()
    before = _service_order_count()
    result = _decompose()
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"
    assert _service_order_count() == before, "nothing is created"


def test_service_ordering__decomposition__closed_payload_400_naming_key() -> None:
    """T-6: a key outside the decomposition allowlist is rejected naming the
    key (the command is closed against {productOrderId})."""
    _register_order()
    before = _service_order_count()
    result = _decompose(key="key-closed", state="completed")
    _assert_tmf_error(result, 400)
    assert "state" in result.body["message"], "the message names the offending key"
    assert _service_order_count() == before, "nothing is stored"


def test_service_ordering__decomposition__non_uuid_product_order_id_400() -> None:
    """TM-SO-02: a traversal-shaped productOrderId is rejected 400 naming the
    field, before any outbound call."""
    result = _decompose("../../admin", key="key-traversal")
    _assert_tmf_error(result, 400)
    assert "productOrderId" in result.body["message"]
    # No outbound call was made (the fake client recorded none).
    assert product_orders().calls == []


# ---------------------------------------------------------------------------
# Requirement: Decomposition failures are reported, not silent
# ---------------------------------------------------------------------------


def test_service_ordering__missing_rule__fails_visibly_report_retrievable() -> None:
    """Scenario: Missing rule fails decomposition visibly + Scenario: Failure
    report is retrievable per product order."""
    _register_order()
    catalog().evaluations[ACTIVE_PSV_ID] = evaluation_result("NO_ACTIVE_RULE")
    before = _service_order_count()
    _clear_outbox()
    result = _decompose(key="key-no-rule")
    _assert_tmf_error(result, 400)
    assert "no applicable rule" in result.body["message"].lower()
    assert _service_order_count() == before, "no service orders are stored"
    # Exactly one DecompositionFailedEvent.
    failed = [
        env
        for env in published_envelopes()
        if env["type"] == "galaxy.service-ordering.DecompositionFailedEvent"
    ]
    assert len(failed) == 1
    assert failed[0]["orderid"] == PO_ID
    # The failure report is retrievable per product order.
    run = call("GET", f"{DECOMPOSITION}/{PO_ID}")
    assert run.status == 200
    assert run.body["status"] == "failed"
    assert run.body["failureReport"]["reasonCode"] == "NO_ACTIVE_RULE"


def test_service_ordering__condition_mismatch__fails_naming_item() -> None:
    """Scenario: Condition matching no item fails decomposition."""
    _register_order()
    catalog().evaluations[ACTIVE_PSV_ID] = evaluation_result("NO_APPLICABLE_RULE")
    before = _service_order_count()
    result = _decompose(key="key-no-match")
    _assert_tmf_error(result, 400)
    assert (
        "productOrderItem" in result.body["message"]
        or "item" in result.body["message"].lower()
    )
    assert _service_order_count() == before, "no service orders are stored"


def test_service_ordering__non_fulfillable_target__fails_naming_spec() -> None:
    """Scenario: Non-fulfillable target fails decomposition."""
    _register_order()
    catalog().evaluations[ACTIVE_PSV_ID] = evaluation_result(
        "MATCHED",
        results=matched_results(NON_FULFILLABLE_SPEC_ID),
    )
    before = _service_order_count()
    result = _decompose(key="key-not-fulfillable")
    _assert_tmf_error(result, 400)
    assert NON_FULFILLABLE_SPEC_ID in result.body["message"], "the message names ss-x"
    assert "not fulfillable" in result.body["message"].lower()
    assert _service_order_count() == before, "no service orders are stored"


def test_service_ordering__unknown_product_order__404_nothing_stored() -> None:
    """A decomposition trigger for an unknown product order is a 404 (the
    order does not exist — not an outage)."""
    before = _service_order_count()
    result = _decompose(key="key-unknown-order")
    _assert_tmf_error(result, 404)
    assert _service_order_count() == before


# ---------------------------------------------------------------------------
# Requirement: Catalog unavailability fails decomposition cleanly
# ---------------------------------------------------------------------------


def test_service_ordering__catalog_unavailable__503_nothing_stored_retry_one_set() -> (
    None
):
    """Scenario: Catalog unavailable fails cleanly and a retry creates one
    set."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    _register_order()
    set_catalog(
        raises=TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
        )
    )
    before = _service_order_count()
    result = _decompose(key="key-catalog-out")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "DependencyUnavailable"
    assert _service_order_count() == before, "no service orders are stored"
    assert _outbox_rows() == [], "nothing is stored — no outbox row either"
    # Retry after the catalog becomes readable again: exactly one set.
    set_catalog()
    retry = _decompose(key="key-catalog-out-retry")
    assert retry.status == 201
    assert _service_order_count() == 1


def test_service_ordering__product_order_unavailable__503_nothing_stored() -> None:
    """The product order itself unreadable is the same clean 503."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    set_product_orders(
        raises=TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
        )
    )
    result = _decompose(key="key-order-out")
    _assert_tmf_error(result, 503)
    assert _service_order_count() == 0


# ---------------------------------------------------------------------------
# Requirement: Service order retrieval follows TMF630 conventions
# ---------------------------------------------------------------------------


def test_service_ordering__collection__paginated_with_totals() -> None:
    """Scenario: Collection retrieval is paginated with totals."""
    # Seed 3 service orders (3 product orders, one item each).
    for index in range(3):
        _register_order(f"a1b2c3d4-0000-4000-8000-0000000000{10 + index}")
        _decompose(
            f"a1b2c3d4-0000-4000-8000-0000000000{10 + index}",
            key=f"key-page-{index}",
        )
    page = call("GET", f"{COLLECTION}?offset=0&limit=2")
    assert page.status == 200
    assert len(page.body) <= 2
    assert page.headers["x-total-count"] == "3"
    assert page.headers["x-result-count"] == str(len(page.body))


def test_service_ordering__collection__filterable_by_product_order() -> None:
    """Scenario: Collection is filterable by product order."""
    _register_order(PO_ID)
    _register_order(PO_ID_2)
    _decompose(PO_ID, key="key-filter-1")
    _decompose(PO_ID_2, key="key-filter-2")
    filtered = call("GET", f"{COLLECTION}?productOrderId={PO_ID}")
    assert filtered.status == 200
    assert len(filtered.body) == 1
    assert filtered.body[0]["relatedEntity"][0]["id"] == PO_ID


def test_service_ordering__collection__filterable_by_state() -> None:
    """The collection is filterable by state (exact match)."""
    _register_order()
    _decompose(key="key-state-filter")
    matched = call("GET", f"{COLLECTION}?state=acknowledged")
    assert matched.status == 200
    assert len(matched.body) == 1
    empty = call("GET", f"{COLLECTION}?state=completed")
    assert empty.status == 200
    assert empty.body == []


def test_service_ordering__collection__invalid_state_filter_400() -> None:
    """A state filter outside the enum is a 400."""
    result = call("GET", f"{COLLECTION}?state=notAState")
    _assert_tmf_error(result, 400)


def test_service_ordering__read_by_id__unknown_returns_404() -> None:
    """Scenario: Read by id returns the order; unknown id returns 404."""
    body = _decompose_and_read()
    read = call("GET", _item(body["id"]))
    assert read.status == 200
    assert read.body["id"] and read.body["href"] and read.body["@type"]
    unknown = call("GET", _item("b1c2d3e4-0000-4000-8000-0000000000ff"))
    _assert_tmf_error(unknown, 404)


def test_service_ordering__fields__unknown_attribute_400() -> None:
    """An unknown ``fields=`` attribute is a 400 (the allow-list)."""
    result = call("GET", f"{COLLECTION}?fields=notAnAttribute")
    _assert_tmf_error(result, 400)
    assert "notAnAttribute" in result.body["message"]


def test_service_ordering__fields__selection_projects() -> None:
    """``fields=`` projects the response (identity fields always survive)."""
    _register_order()
    _decompose(key="key-fields")
    selected = call("GET", f"{COLLECTION}?fields=category")
    assert selected.status == 200
    for item in selected.body:
        assert {"id", "href", "@type", "state"} <= set(item)
        assert "serviceOrderItem" not in item


# ---------------------------------------------------------------------------
# Requirement: Service-order commands require service-ordering authorization
# ---------------------------------------------------------------------------


def test_service_ordering__unauthenticated__401_tmf_shape_no_state_change() -> None:
    """Scenario: Unauthenticated trigger is rejected."""
    _register_order()
    before = _service_order_count()
    result = call(
        "POST",
        DECOMPOSITION,
        headers={"Authorization": None, "Idempotency-Key": "key-no-token"},
        json_body={"productOrderId": PO_ID},
    )
    _assert_tmf_error(result, 401)
    assert _service_order_count() == before, "no service orders are created"


def test_service_ordering__caller_without_action__403_nothing_created() -> None:
    """Scenario: Caller without service-ordering authorization is forbidden.

    The baseline count is taken before the scripted deny (a read is itself
    policy-decided) and re-checked after restoring the healthy default.
    """
    _register_order()
    before = _service_order_count()
    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    result = _decompose(key="key-denied")
    _assert_tmf_error(result, 403)
    clear_policy()
    set_caller(ORDER_OPERATIONS_CALLER)
    assert _service_order_count() == before, "no service orders are created"


def test_service_ordering__authorized_machine_caller__201() -> None:
    """Scenario: Authorized machine caller is accepted."""
    _register_order()
    set_caller(M2M_CALLER)
    created = _decompose(key="key-machine")
    assert created.status == 201
    assert created.body["state"] == "acknowledged"


def test_service_ordering__policy_allowed_project_manager__reads_only_assigned_customers_service_orders() -> (
    None
):
    """Scenarios: A policy-allowed project manager reads only assigned customers'
    service orders / A policy-denied caller cannot read service orders.

    Rewritten auth-only pin (scope-order-reads-to-assigned-customers tasks 8.2
    and 8.3; previously ``test_service_ordering__any_authenticated_caller__can_read``
    asserted 200 under EXPLICIT_DENY): reads are policy-decided. A policy allow
    for a customer-scoped PM (assigned only to customer-a) returns 200 with
    only customer-a's service order and scoped totals; a scripted policy deny
    returns 403 TMF Error with no service order data and no count headers.
    """
    po_a = PO_ID
    po_b = PO_ID_2
    _register_order(po_a)
    _register_order(po_b)
    created_a = _decompose(po_a, key="key-read-seed-a")
    created_b = _decompose(po_b, key="key-read-seed-b")
    assert created_a.status == 201, created_a.body
    assert created_b.status == 201, created_b.body
    # Scope projection: po-a belongs to customer-a, po-b to customer-b; the
    # contract PM caller is assigned only to customer-a.
    dsql().seed(
        "product_order_customer",
        [
            {"product_order_id": po_a, "customer_key": "customer-a", "inherited": False},
            {"product_order_id": po_b, "customer_key": "customer-b", "inherited": False},
        ],
    )
    dsql().seed(
        "identity_customer_assignment",
        [{"user_id": PM_CALLER.subject, "customer_key": "customer-a"}],
    )
    set_caller(PM_CALLER)
    allowed = call("GET", COLLECTION)
    assert allowed.status == 200, allowed.body
    assert allowed.headers["x-total-count"] == "1"
    assert allowed.headers["x-result-count"] == "1"
    assert [item["id"] for item in allowed.body] == [created_a.body["id"]]
    # A scripted deny refuses the read 403 TMF Error only, no data or counts.
    set_policy(decision="EXPLICIT_DENY")
    denied = call("GET", COLLECTION)
    _assert_tmf_error(denied, 403)
    assert set(denied.body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }
    assert "x-total-count" not in denied.headers
    assert "x-result-count" not in denied.headers
    assert str(created_a.body["id"]) not in str(denied.body)


def test_service_ordering__policy_unavailable__503_fail_closed() -> None:
    """T-11: an unavailable policy service fails closed — access is never
    granted without an explicit allow.

    The baseline count is taken before the outage (a read is itself
    policy-decided) and re-checked after restoring the healthy default.
    """
    _register_order()
    before = _service_order_count()
    set_policy(raises=RuntimeError("VP timeout"))
    result = _decompose(key="key-vp-outage")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"
    clear_policy()
    assert _service_order_count() == before, "fail closed — nothing is created"


# ---------------------------------------------------------------------------
# Requirement: Service order state machine follows TMF641 and publishes events
# ---------------------------------------------------------------------------


def test_service_ordering__creation__publishes_exactly_one_create_event() -> None:
    """Scenario: Creation publishes exactly one create event."""
    _register_order()
    _clear_outbox()
    created = _decompose(key="key-create-event")
    assert created.status == 201
    creates = [
        env
        for env in published_envelopes()
        if env["type"] == "galaxy.service-ordering.ServiceOrderCreateEvent"
    ]
    assert len(creates) == 1, "exactly one ServiceOrderCreateEvent"
    env = creates[0]
    assert env["subject"] == created.body["id"], "subject = the service order id"
    assert env["orderid"] == PO_ID, "orderid extension = the product order id"
    assert env.get("correlationid"), "correlationid extension populated"


def test_service_ordering__state_change__publishes_exactly_one_event() -> None:
    """Scenario: State change publishes exactly one event."""
    _register_order()
    body = _decompose_and_read(key="key-state-event")
    _clear_outbox()
    published_envelopes().clear()
    report = _report(body["id"], "firstActivity", key="key-first-activity")
    assert report.status == 200
    assert report.body["state"] == "inProgress"
    changes = [
        env
        for env in published_envelopes()
        if env["type"] == "galaxy.service-ordering.ServiceOrderStateChangeEvent"
    ]
    assert len(changes) == 1, "exactly one ServiceOrderStateChangeEvent"
    env = changes[0]
    assert env["subject"] == body["id"]
    assert env["orderid"] == PO_ID
    assert env.get("correlationid")


def test_service_ordering__invalid_transition__409_state_unchanged() -> None:
    """Scenario: Invalid transition is rejected — a report whose mapped
    transition is not allowed (acknowledged → completed) is a 409."""
    _register_order()
    body = _decompose_and_read(key="key-invalid-transition")
    _clear_outbox()
    published_envelopes().clear()
    result = _report(body["id"], "workComplete", key="key-work-complete")
    _assert_tmf_error(result, 409)
    assert _state_of(body["id"]) == "acknowledged", "the state is unchanged"
    assert _outbox_rows() == [], "no event is published for a rejected transition"


def test_service_ordering__held_order__frozen_until_resumed() -> None:
    """Scenario: A held service order is frozen until resumed."""
    _register_order()
    body = _decompose_and_read(key="key-held")
    # acknowledged → inProgress (first activity).
    advanced = _report(body["id"], "firstActivity", key="key-advance")
    assert advanced.status == 200
    # inProgress → held.
    held = _hold(body["id"], key="key-hold")
    assert held.status == 200
    assert held.body["state"] == "held"
    # A state-changing report while held is a 409; the state remains held.
    refused = _report(body["id"], "workComplete", key="key-held-report")
    _assert_tmf_error(refused, 409)
    assert _state_of(body["id"]) == "held"
    # The hold is released: held → inProgress.
    resumed = _unhold(body["id"], key="key-unhold")
    assert resumed.status == 200
    assert resumed.body["state"] == "inProgress"


def test_service_ordering__first_activity__advances_to_in_progress() -> None:
    """Scenario: First fulfillment activity advances the service order."""
    _register_order()
    body = _decompose_and_read(key="key-first-activity-2")
    report = _report(body["id"], "firstActivity", key="key-first-activity-3")
    assert report.status == 200
    assert report.body["state"] == "inProgress"


def test_service_ordering__redelivered_report__changes_nothing() -> None:
    """Scenario: Redelivered fulfillment report changes nothing."""
    _register_order()
    body = _decompose_and_read(key="key-redeliver")
    _clear_outbox()
    published_envelopes().clear()
    first = _report(body["id"], "firstActivity", key="key-report-once")
    assert first.status == 200
    rows_after_first = len(_outbox_rows())
    replay = _report(body["id"], "firstActivity", key="key-report-once")
    assert replay.status == 200, "the original result is returned"
    assert replay.body["id"] == body["id"]
    assert _state_of(body["id"]) == "inProgress"
    # No second state change: the outbox gained no new row for the replay.
    assert len(_outbox_rows()) == rows_after_first


def test_service_ordering__report__missing_idempotency_key_400() -> None:
    """A status report without its required Idempotency-Key is a 400."""
    _register_order()
    body = _decompose_and_read(key="key-report-nokey")
    result = _report(body["id"], "firstActivity")
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


def test_service_ordering__report__unknown_item_id_400() -> None:
    """A PONR fact for an item that is not an item of the service order is a
    400."""
    _register_order()
    body = _decompose_and_read(key="key-ponr-unknown")
    result = _report(
        body["id"],
        "firstActivity",
        key="key-ponr-unknown-2",
        items=[{"itemId": "not-an-item", "pastPONR": True}],
    )
    _assert_tmf_error(result, 400)


def test_service_ordering__report__unknown_order_404() -> None:
    """A report for an unknown service order is a 404."""
    result = _report("b1c2d3e4-0000-4000-8000-0000000000ff", "firstActivity", key="k")
    _assert_tmf_error(result, 404)


def test_service_ordering__report__closed_payload_400_naming_key() -> None:
    """T-6: a key outside the report allowlist is rejected naming the key."""
    _register_order()
    body = _decompose_and_read(key="key-report-closed")
    result = call(
        "POST",
        f"{_item(body['id'])}/fulfillmentStatusReport",
        headers={"Idempotency-Key": "key-report-closed-2"},
        json_body={"signal": "firstActivity", "state": "completed"},
    )
    _assert_tmf_error(result, 400)
    assert "state" in result.body["message"]


def test_service_ordering__hold__from_non_in_progress_409() -> None:
    """A hold from any state other than inProgress is a 409."""
    _register_order()
    body = _decompose_and_read(key="key-hold-409")
    result = _hold(body["id"], key="key-hold-409-2")
    _assert_tmf_error(result, 409)
    assert _state_of(body["id"]) == "acknowledged"


# ---------------------------------------------------------------------------
# Requirement: Product order cancellation propagates to service orders
# ---------------------------------------------------------------------------


def test_service_ordering__cancel_acknowledged__immediate_cancelled_events() -> None:
    """Scenario: Cancellation of service orders with no fulfillment work
    completes immediately."""
    _register_order()
    body = _decompose_and_read(key="key-cancel-immediate")
    _clear_outbox()
    published_envelopes().clear()
    result = _cancel(body["id"], key="key-cancel-1")
    assert result.status == 201
    assert result.headers.get("location"), "201 carries the cancellation Location"
    assert result.headers.get("x-serviceorderstate") == "cancelled"
    assert result.body["@type"] == "CancelServiceOrder"
    assert _state_of(body["id"]) == "cancelled"
    # Three events in one transaction: cancel-create, cancel-state-change and
    # the order's own state change.
    types = [env["type"] for env in published_envelopes()]
    assert types.count("galaxy.service-ordering.CancelServiceOrderCreateEvent") == 1
    assert (
        types.count("galaxy.service-ordering.CancelServiceOrderStateChangeEvent") == 1
    )
    assert types.count("galaxy.service-ordering.ServiceOrderStateChangeEvent") == 1


def test_service_ordering__cancel_in_progress__pending_cancellation() -> None:
    """Scenario: Cancellation propagates before PONR — an inProgress service
    order moves to pendingCancellation (the cancellationConfirmed report then
    completes it)."""
    _register_order()
    body = _decompose_and_read(key="key-cancel-pending")
    _report(body["id"], "firstActivity", key="key-cancel-pending-advance")
    result = _cancel(body["id"], key="key-cancel-2")
    assert result.status == 201
    assert result.headers.get("x-serviceorderstate") == "pendingCancellation"
    assert _state_of(body["id"]) == "pendingCancellation"
    # Downstream confirms: pendingCancellation → cancelled.
    confirmed = _report(body["id"], "cancellationConfirmed", key="key-confirm")
    assert confirmed.status == 200
    assert confirmed.body["state"] == "cancelled"


def test_service_ordering__cancel_final_state__409_unchanged() -> None:
    """A cancellation on a final state is a 409; the state is unchanged."""
    _register_order()
    body = _decompose_and_read(key="key-cancel-final")
    _report(body["id"], "firstActivity", key="key-cancel-final-advance")
    _report(body["id"], "workComplete", key="key-cancel-final-complete")
    assert _state_of(body["id"]) == "completed"
    result = _cancel(body["id"], key="key-cancel-3")
    _assert_tmf_error(result, 409)
    assert _state_of(body["id"]) == "completed"


def test_service_ordering__cancel_active_cancellation__409() -> None:
    """A cancellation with an active cancellation already is a 409."""
    _register_order()
    body = _decompose_and_read(key="key-cancel-active")
    _report(body["id"], "firstActivity", key="key-cancel-active-advance")
    first = _cancel(body["id"], key="key-cancel-4")
    assert first.status == 201
    second = _cancel(body["id"], key="key-cancel-5")
    _assert_tmf_error(second, 409)


def test_service_ordering__cancel_past_ponr__reported_not_cancelled() -> None:
    """Scenario: Work past PONR is reported, not silently cancelled."""
    _register_order()
    body = _decompose_and_read(key="key-cancel-ponr")
    item_id = body["serviceOrderItem"][0]["id"]
    # Downstream reports the item past PONR.
    ponr = _report(
        body["id"],
        "firstActivity",
        key="key-cancel-ponr-ponr",
        items=[
            {
                "itemId": item_id,
                "pastPONR": True,
                "reportedBy": "cosmos-simulator",
                "details": "Installation crew dispatched.",
            }
        ],
    )
    assert ponr.status == 200
    result = _cancel(body["id"], key="key-cancel-6")
    assert result.status == 201, "the cancellation record is created"
    # The state is unchanged (no X-ServiceOrderState header — nothing moved).
    assert "x-serviceorderstate" not in result.headers
    assert _state_of(body["id"]) == "inProgress"
    # The PONR report is retrievable on the cancellation record.
    cancellation = call("GET", f"{CANCEL_COLLECTION}/{result.body['id']}")
    assert cancellation.status == 200
    assert cancellation.body["pastPonrReport"]["pastPONR"] is True
    assert (
        cancellation.body["pastPonrReport"]["items"][0]["serviceOrderItemId"] == item_id
    )


def test_service_ordering__cancel__missing_idempotency_key_400() -> None:
    """A cancellation without its required Idempotency-Key is a 400."""
    _register_order()
    body = _decompose_and_read(key="key-cancel-nokey")
    result = _cancel(body["id"])
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


def test_service_ordering__cancel__closed_payload_400_naming_key() -> None:
    """T-6: a key outside the cancel allowlist is rejected naming the key."""
    _register_order()
    body = _decompose_and_read(key="key-cancel-closed")
    result = _cancel(body["id"], key="key-cancel-closed-2", state="cancelled")
    _assert_tmf_error(result, 400)
    assert "state" in result.body["message"]


def test_service_ordering__cancel_item__unknown_404() -> None:
    """Reading an unknown cancellation is a 404."""
    result = call("GET", f"{CANCEL_COLLECTION}/c2d3e4f5-0000-4000-8000-0000000000ff")
    _assert_tmf_error(result, 404)


# ---------------------------------------------------------------------------
# Galaxy extension: GET /decomposition/{productOrderId}
# ---------------------------------------------------------------------------


def test_service_ordering__decomposition_run__succeeded_record() -> None:
    """The run record for a successful decomposition."""
    _register_order()
    body = _decompose_and_read(key="key-run-record")
    run = call("GET", f"{DECOMPOSITION}/{PO_ID}")
    assert run.status == 200
    assert run.body["status"] == "succeeded"
    assert run.body["kind"] == "create"
    assert run.body["serviceOrder"]["id"] == body["id"]
    # The handler omits null optional members (the schema does not require
    # them; the contract example shows them as null — a cosmetic drift
    # recorded in factory/test-report.md, not a schema violation).
    assert run.body.get("failureReport") is None


def test_service_ordering__decomposition_run__unknown_404() -> None:
    """An unknown product order id (no run recorded) is a 404."""
    result = call("GET", f"{DECOMPOSITION}/a1b2c3d4-0000-4000-8000-0000000000ff")
    _assert_tmf_error(result, 404)


def test_service_ordering__decomposition_run__non_uuid_path_400() -> None:
    """TM-SO-02: a non-UUID path parameter is a 400 naming the field."""
    result = call("GET", f"{DECOMPOSITION}/not-a-uuid")
    _assert_tmf_error(result, 400)
    assert "productOrderId" in result.body["message"]


# ---------------------------------------------------------------------------
# PATCH (merge-patch) — closed payload + state guard
# ---------------------------------------------------------------------------


def test_service_ordering__patch__updates_patchable_field() -> None:
    """A patchable field is updated; the response carries it."""
    _register_order()
    body = _decompose_and_read(key="key-patch")
    patched = call(
        "PATCH",
        _item(body["id"]),
        json_body={"category": "enterprise"},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200
    assert patched.body["category"] == "enterprise"


@pytest.mark.parametrize(
    "key", ["state", "id", "href", "orderDate", "relatedEntity", "serviceOrderItem"]
)
def test_service_ordering__patch__mass_assignment_400_naming_key(key: str) -> None:
    """T-5: any key outside the patchable allowlist is rejected 400 naming the
    key, in every state."""
    _register_order()
    body = _decompose_and_read(key=f"key-patch-mass-{key}")
    refused = call(
        "PATCH",
        _item(body["id"]),
        json_body={key: "injected"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert key in refused.body["message"], "the message names the offending key"


def test_service_ordering__patch__null_value_400() -> None:
    """A null value in a merge-patch is a 400 (no partial-delete semantics)."""
    _register_order()
    body = _decompose_and_read(key="key-patch-null")
    refused = call(
        "PATCH",
        _item(body["id"]),
        json_body={"category": None},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)


def test_service_ordering__patch__outside_patchable_states_409() -> None:
    """A valid payload on a non-patchable state (completed) is a 409 and
    leaves the order unchanged."""
    _register_order()
    body = _decompose_and_read(key="key-patch-guard")
    _report(body["id"], "firstActivity", key="key-patch-guard-advance")
    _report(body["id"], "workComplete", key="key-patch-guard-complete")
    refused = call(
        "PATCH",
        _item(body["id"]),
        json_body={"category": "enterprise"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    read = call("GET", _item(body["id"]))
    assert read.body["state"] == "completed"


# ---------------------------------------------------------------------------
# Router-level shapes
# ---------------------------------------------------------------------------


def test_service_ordering__unknown_route__tmf_404() -> None:
    """A route that matches nothing is answered with a TMF-shaped 404."""
    result = call("GET", f"{BASE}/notAResource")
    _assert_tmf_error(result, 404)


def test_service_ordering__unknown_method_on_known_path__404() -> None:
    """An undeclared method on a known route family is a TMF-shaped 404 (the
    router's method gating — not the RFC 405 convention)."""
    result = call("DELETE", COLLECTION)
    _assert_tmf_error(result, 404)


# ---------------------------------------------------------------------------
# Requirement: Umbrella orders and their revisions are excluded from
# decomposition (add-project-hierarchy-model, task 8.2 — the sync trigger
# refusal shape; the acceptance-event exclusion is test_decomposition_exclusion).
# ---------------------------------------------------------------------------


def test_service_ordering__umbrella__sync_trigger_refused_409_with_no_run() -> None:
    """Scenario: A synchronous decomposition trigger for an umbrella order is
    refused — TMF 409 DecompositionExcluded naming the reason and the order,
    no service order exists and no decomposition run is recorded."""
    product_orders().orders[PO_ID] = product_order(
        PO_ID, orderClassification="umbrella"
    )
    refused = _decompose(PO_ID, key="key-umbrella-refused")
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "DecompositionExcluded"
    assert PO_ID in refused.body["message"]
    assert "umbrella" in refused.body["message"]
    assert _service_order_count() == 0
    run = call("GET", f"{DECOMPOSITION}/{PO_ID}")
    assert run.status == 404, "no decomposition run is recorded"
    assert _outbox_rows() == []


def test_service_ordering__umbrella_revision__sync_trigger_refused_409_with_no_run() -> (
    None
):
    """Scenario: A synchronous decomposition trigger for a revision of an
    umbrella order is refused the same way (no service order, no run)."""
    product_orders().orders[PO_ID] = product_order(
        PO_ID, orderClassification="umbrellaRevision"
    )
    refused = _decompose(PO_ID, key="key-umbrella-rev-refused")
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "DecompositionExcluded"
    assert PO_ID in refused.body["message"]
    assert _service_order_count() == 0
    run = call("GET", f"{DECOMPOSITION}/{PO_ID}")
    assert run.status == 404, "no decomposition run is recorded"
    assert _outbox_rows() == []
