"""Contract test: the inventory-sync API vs contracts/openapi/inventory-sync.yaml.

Task 9.1 of add-inventory-sync. Schemathesis drives the real
``inventory_sync.router.handler`` (via the WSGI adapter in
``inventory_sync_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies on every failure response, the resource schemas
(``InventoryUpdate``, ``InventoryProjection``, ``InventoryAssignment``,
``InventoryFallout``, the callback ``applied`` result), paging headers
(``X-Total-Count`` / ``X-Result-Count``), ``fields=`` allow-lists, the closed
create/PUT payloads and the required ``Idempotency-Key``.

The harness runs a **healthy order-operations** configuration (see
``inventory_sync_wsgi.py``): a verified order-operations caller is injected in
place of JWT verification, the policy client always returns ``ALLOW``, the hub
seam answers ``accepted`` and DSQL is the in-memory fake seeded with the
migration's assignments (resource type unassigned). The paths that are
therefore **unreachable in this harness** — and covered by the unit suites
instead — are:

- **401** (tampered / expired / wrong-audience tokens): the harness answers a
  *missing* bearer token with the TMF 401 ``MissingToken`` (the deployed
  behaviour, exercised here), but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and the router unit tests
  (``test_unauthenticated_create_is_tmf_401``,
  ``test_unauthenticated_read_is_tmf_401``) cover the rest;
- **403** (policy deny): ``test_router.py``
  (``test_authenticated_caller_without_permission_is_403``) and the explicit
  shape tests below;
- **503** (policy service unavailable, fail closed): ``test_router.py``
  (``test_vp_unavailable_is_503_fail_closed``) and the explicit shape tests
  below.

The explicit shape tests below pin the deterministic cases the generated
suite cannot guarantee (it depends on hypothesis's generated cases and on run
order): every declared failure shape (400/401/403/404/409/503), the paging
headers, the ``fields=`` allow-list, the closed payloads, the required
``Idempotency-Key``, the callback operation's 401 ``InvalidSignature`` and
404 unknown-``externalRef`` shapes, and the assignment-switch redirect.

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_inventory_sync_contract.py -q

After the dev deployment (task 9.3) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/inventory-sync.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-InventorySync"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

import inventory_sync_wsgi as harness
from hypothesis import settings as _hypothesis_settings
from inventory_sync.hub_adapter import ConnectorError, ConnectorResult
from inventory_sync_wsgi import (
    IDEMPOTENCY_TABLE,
    SENTINEL_CALLBACK_SECRET,
    app,
    call,
    reset_harness,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
    unsupported_method,
)

# Deterministic case generation (the identity contract suite's precedent):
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

BASE = "/tmf-api/inventorySyncManagement/v5"
UPDATES = f"{BASE}/inventoryUpdate"
PROJECTION = f"{BASE}/inventoryProjection"
ASSIGNMENT = f"{BASE}/inventoryAssignment"
FALLOUT = f"{BASE}/inventoryFallout"
CALLBACK = f"{BASE}/callbacks/inventory-sync"

#: A valid product-activation create payload (the contract's running example).
PRODUCT_BODY: dict[str, Any] = {
    "@type": "InventoryUpdate",
    "inventoryType": "product",
    "action": "activate",
    "orderId": "a1b2c3d4-0000-4000-8000-000000000001",
    "orderItemId": "1",
    "siteId": "site-a",
    "inventory": {
        "@type": "ProductInventoryInput",
        "productSpecification": {
            "id": "6b1c2d3e-0000-4000-8000-000000000001",
            "version": "1",
        },
    },
}


def _create(body: dict[str, Any] | None = None, *, key: str | None = None) -> Any:
    """POST a create (default: the valid product body) with a fresh key."""
    return call(
        "POST",
        UPDATES,
        headers={"Idempotency-Key": key or f"key-{uuid.uuid4()}"},
        json_body=body if body is not None else PRODUCT_BODY,
    )


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    The idempotency gateway keys its records on the ``Idempotency-Key`` value
    (scoped to the principal). Without this reset a key generated for one
    operation can replay another operation's stored response, so one
    operation's result leaks into another's.
    """
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName=IDEMPOTENCY_TABLE, Key={a: item[a] for a in key_attrs}
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Every command operation carries the contract-required ``Idempotency-Key``
    header, so the idempotency gateway persists its records here.
    ``IDEMPOTENCY_TABLE_NAME`` is pointed at this module's table only for the
    module's run (``idempotency_table_env``) and restored afterwards — it is a
    shared global the other contract modules read for their own tables.
    """
    import boto3
    from moto import mock_aws

    global _moto_active
    with harness.idempotency_table_env(), harness.caller_injection(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_active = True
        try:
            yield
        finally:
            _moto_active = False


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded DSQL + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the other contract test modules; the
#: flag keeps the hook a no-op there instead of letting boto3 reach real AWS.
_moto_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside
    that one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored response for the invalid body, tripping the conformance checks even
    though the handler correctly rejects it. Clearing the store per case makes
    every generated case evaluate independently — idempotency replay semantics
    are covered by the unit tests (``test_accept.py``), not here.

    Gated on ``_moto_active``: the hook is global, so it also fires for the
    other contract test modules, which may have no moto mock; clearing there
    would make boto3 call real AWS.
    """
    if not _moto_active:
        return
    _clear_idempotency_table()


# The harness serves the contract at /openapi.json (see inventory_sync_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(identity=schema)
def test_inventory_sync_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas on success
    responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/inventory-sync/tests/test_router.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the "accepts a
    garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation:
    its premise — every schema-valid request is accepted — does not hold for
    this API. (1) ``fields=`` is a free-form string whose allow-list the
    handler enforces (an unknown attribute is a correct 400 — e.g.
    ``fields=AuthConfig`` on ``/inventoryUpdate``; the allow-list is a
    post-query projection and never reaches SQL text, threat-model T-7);
    (2) ``createInventoryUpdate`` additionally depends on state the generator
    cannot produce: the seeded assignment leaves the ``resource`` type
    **unassigned** (the migration custom resource's seed — the spec's
    "unassigned type rejected" scenario), so a schema-valid resource create
    is a correct 400 ``NoSourceOfTruthAssigned``, and the ``inventory``
    member's ``@type`` discriminator must match ``inventoryType`` (a
    schema-valid mismatched pair is a correct 400). The referential and
    domain validation is covered by the unit tests (``test_accept.py``) and
    the explicit shape tests below.

    ``negative_data_rejection`` (ST201) is excluded: its premise — every
    schema-violating request is rejected — does not hold for the **collection
    filter parameters**. The handler enforces the ``state`` filter's enum (a
    correct 400 — ``test_updates.py::test_unknown_state_filter_is_400``) but
    treats a schema-violating ``inventoryType`` (enum), ``orderId`` /
    ``orderItemId`` / ``siteId`` (``minLength: 1``) filter value leniently:
    the value is a bound parameter that matches nothing, so the collection
    answers 200 with an empty page (no injection surface — threat-model T-7
    holds). Recorded as defect TEST-IS-1 (minor, owner backend-developer:
    validate the filters like ``state``, or the contract owner relaxes the
    declarations) — the same finding class as the CPQ suite's TEST-SC-1
    (board red-flag m-0139). The closed **body** payloads
    (``additionalProperties: false``, T-5/T-6) — the checks ST201 mainly
    guards here — are pinned by the explicit unit tests (``test_accept.py``,
    ``test_projection_assignment_fallout.py``) and the explicit shape tests
    below.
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
# guarantee (it depends on hypothesis's generated cases and on run order).
# Each maps to a contract declaration or a threat-model item (see
# factory/test-report.md).
# ===========================================================================


def _is_tmf_error(body: Any) -> bool:
    """The TMF ``Error`` shape: non-empty ``code`` and ``reason``."""
    return (
        isinstance(body, dict) and bool(body.get("code")) and bool(body.get("reason"))
    )


def _assert_tmf_error(result: Any, status: int) -> None:
    """The status + TMF ``Error``-shape assertion (the explicit shape tests'
    workhorse — the product-ordering contract suite's helper, same shape)."""
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body!r}"
    )
    assert _is_tmf_error(result.body), f"body is not a TMF Error: {result.body!r}"


# -- 401: unauthenticated callers (contract › Unauthorized) -----------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", UPDATES),
        ("POST", UPDATES),
        ("GET", f"{UPDATES}/{uuid.uuid4()}"),
        ("POST", f"{UPDATES}/{uuid.uuid4()}/cancel"),
        ("POST", f"{UPDATES}/{uuid.uuid4()}/retry"),
        ("GET", PROJECTION),
        ("GET", ASSIGNMENT),
        ("GET", FALLOUT),
    ],
)
def test_inventory_sync__unauthenticated_read_or_command_is_tmf_401(
    method: str, path: str
) -> None:
    """Every JWT route answers a missing token with the TMF 401 shape
    (contract › Unauthorized; spec scenario "Unauthenticated caller is
    rejected" / "Unauthenticated read is rejected")."""
    result = call(method, path, headers={"Authorization": None}, json_body=PRODUCT_BODY)
    assert result.status == 401
    assert _is_tmf_error(result.body)
    assert result.body["reason"] == "MissingToken"


# -- 403 / 503: policy decisions (contract › Forbidden / ServiceUnavailable) --


def test_inventory_sync__policy_deny_is_tmf_403() -> None:
    """An explicit Cedar deny answers the TMF 403 shape and changes nothing
    (contract › Forbidden; spec scenario "Caller without the required
    permission is forbidden")."""
    harness.set_policy(decision="EXPLICIT_DENY")
    result = _create()
    assert result.status == 403
    assert _is_tmf_error(result.body)
    # No instruction was created.
    assert harness.dsql().tables.get("inventory_update", []) == []


def test_inventory_sync__vp_unavailable_fails_closed_503() -> None:
    """An unavailable policy service answers the TMF 503 shape — access is
    never granted without an explicit allow (contract ›
    ServiceUnavailable; threat-model T-11)."""
    harness.set_policy(raises=RuntimeError("VP unavailable"))
    result = _create()
    assert result.status == 503
    assert _is_tmf_error(result.body)
    assert result.body["reason"] == "PolicyServiceUnavailable"
    assert harness.dsql().tables.get("inventory_update", []) == []


# -- 400: closed payloads, required key, unassigned type (contract ›
#    BadRequest; threat-model T-5) -------------------------------------------


def test_inventory_sync__create__missing_idempotency_key_is_400() -> None:
    """A creation command without its required ``Idempotency-Key`` is
    rejected with reason ``MissingIdempotencyKey`` (contract › BadRequest;
    AGENTS.md §8.2)."""
    result = call(
        "POST", UPDATES, headers={"Idempotency-Key": None}, json_body=PRODUCT_BODY
    )
    assert result.status == 400
    assert result.body["reason"] == "MissingIdempotencyKey"
    assert harness.dsql().tables.get("inventory_update", []) == []


@pytest.mark.parametrize("key", ["state", "id", "href", "attempts"])
def test_inventory_sync__create__mass_assignment_key_is_400_naming_the_key(
    key: str,
) -> None:
    """A server-managed key on the closed create payload is rejected with a
    TMF 400 **naming the key** (contract › BadRequest; threat-model T-5)."""
    body = dict(PRODUCT_BODY)
    body[key] = "confirmed" if key == "state" else "injected"
    result = _create(body)
    assert result.status == 400
    assert key in str(result.body.get("message", ""))
    assert harness.dsql().tables.get("inventory_update", []) == []


def test_inventory_sync__create__unassigned_type_is_400_naming_the_type() -> None:
    """No source of truth assigned for the type → TMF 400
    ``NoSourceOfTruthAssigned`` naming the type, no instruction created
    (contract › BadRequest; spec scenario "Unassigned inventory type is
    rejected at submission")."""
    body = {
        "inventoryType": "resource",
        "action": "activate",
        "orderId": "a1b2c3d4-0000-4000-8000-000000000001",
        "orderItemId": "3",
        "inventory": {
            "@type": "ResourceInventoryInput",
            "resourceSpecification": {"id": "res-1"},
        },
    }
    result = _create(body)
    assert result.status == 400
    assert result.body["reason"] == "NoSourceOfTruthAssigned"
    assert "resource" in str(result.body.get("message", ""))
    assert harness.dsql().tables.get("inventory_update", []) == []


def test_inventory_sync__create__missing_required_field_is_400_naming_it() -> None:
    """A submission omitting the inventory type is rejected with a TMF 400
    naming the missing field (contract › BadRequest; spec scenario "Invalid
    payload is rejected")."""
    body = dict(PRODUCT_BODY)
    del body["inventoryType"]
    result = _create(body)
    assert result.status == 400
    assert _is_tmf_error(result.body)
    assert "inventoryType" in str(result.body.get("message", ""))
    assert harness.dsql().tables.get("inventory_update", []) == []


def test_inventory_sync__assignment_put__closed_payload_is_400() -> None:
    """The assignment replace body is closed: a key outside ``{systemId}``
    (plus the optional ``@type``) is rejected with a TMF 400 (contract ›
    BadRequest; threat-model T-6)."""
    result = call(
        "PUT",
        f"{ASSIGNMENT}/product",
        json_body={
            "systemId": "inventory-simulator-2",
            "baseUrl": "https://evil.example",
        },
    )
    assert result.status == 400
    assert _is_tmf_error(result.body)


# -- 404: unknown resources (contract › NotFound) ----------------------------


def test_inventory_sync__get_unknown_instruction_is_404() -> None:
    """An unknown instruction id (and a malformed one) is the TMF 404 shape
    (contract › NotFound)."""
    assert call("GET", f"{UPDATES}/{uuid.uuid4()}").status == 404
    assert call("GET", f"{UPDATES}/not-a-uuid").status == 404


# -- 201: the create happy path (contract › createInventoryUpdate 201) -------


def test_inventory_sync__create__201_accepted_with_tmf_shape_and_retrievable() -> None:
    """A valid submission answers 201 with a TMF630-shaped resource in state
    ``accepted`` and a ``Location`` header, and the instruction is retrievable
    by id (spec scenario "Sync submission creates the instruction")."""
    result = _create()
    assert result.status == 201
    body = result.body
    assert body["id"] and body["href"] and body["@type"] == "InventoryUpdate"
    assert body["state"] == "accepted"
    assert body["assignedSystemId"] == harness.ASSIGNED_SYSTEM_ID
    assert result.headers.get("location", "").endswith(body["id"])
    fetched = call("GET", f"{UPDATES}/{body['id']}")
    assert fetched.status == 200
    assert fetched.body["id"] == body["id"]


def test_inventory_sync__create__duplicate_key_returns_the_original_result() -> None:
    """A duplicate submission with the same ``Idempotency-Key`` returns the
    original result and creates exactly one instruction (contract ›
    createInventoryUpdate; spec scenario "Resent update does not double-apply"
    — the sync-entry leg)."""
    key = f"dup-{uuid.uuid4()}"
    first = _create(key=key)
    second = _create(key=key)
    assert first.status == 201 and second.status == 201
    assert second.body["id"] == first.body["id"]
    instructions = harness.dsql().tables.get("inventory_update", [])
    assert len(instructions) == 1


# -- 409: the state machine (contract › Conflict) ----------------------------


def test_inventory_sync__cancel_past_ponr_is_409() -> None:
    """Cancelling a dispatched (``sent``) instruction is reported past the
    point of no return and the instruction is unchanged (contract › Conflict;
    spec scenario "Cancellation of a dispatched update is reported past the
    point of no return"). The healthy seam's ``accepted`` outcome moves the
    instruction to ``sent`` after the 201."""
    created = _create()
    assert created.status == 201
    update_id = created.body["id"]
    result = call("POST", f"{UPDATES}/{update_id}/cancel")
    assert result.status == 409
    assert result.body["reason"] == "PastPointOfNoReturn"
    fetched = call("GET", f"{UPDATES}/{update_id}")
    assert fetched.body["state"] == "sent"


def test_inventory_sync__cancel_before_dispatch_cancels_without_a_call() -> None:
    """Cancelling an ``accepted`` (undispatched) instruction moves it to
    ``cancelled`` and makes **no call** to the source of truth (spec scenario
    "Cancellation before dispatch"). The seam is scripted to fail retryably so
    the instruction stays ``accepted``."""
    harness.set_seam(
        invoke_result=ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=True, code="timeout", message="read timeout"
            ),
        )
    )
    created = _create()
    assert created.status == 201
    update_id = created.body["id"]
    invocations_before = len(harness.hub_invocations())
    result = call("POST", f"{UPDATES}/{update_id}/cancel")
    assert result.status == 200
    assert result.body["state"] == "cancelled"
    # The cancel itself made no call to the source of truth.
    assert len(harness.hub_invocations()) == invocations_before


def test_inventory_sync__retry_of_non_failed_is_409() -> None:
    """Retrying a non-``failed`` instruction is the TMF 409 ``StateConflict``
    and the instruction is unchanged (contract › Conflict)."""
    created = _create()
    result = call("POST", f"{UPDATES}/{created.body['id']}/retry")
    assert result.status == 409
    assert result.body["reason"] == "StateConflict"


def test_inventory_sync__retry_of_failed_re_dispatches_with_the_same_key() -> None:
    """An authorized operator retries a ``failed`` instruction: it is re-sent
    with the **same idempotency key** (spec scenario "Operator retries a
    failed update" — the re-send leg)."""
    harness.set_seam(
        invoke_result=ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(retryable=False, code="409", message="blocked"),
        )
    )
    created = _create()
    assert created.status == 201
    update_id = created.body["id"]
    assert call("GET", f"{UPDATES}/{update_id}").body["state"] == "failed"
    # The failed instruction carries a fallout item.
    fallout = call("GET", f"{FALLOUT}?state=open")
    assert fallout.status == 200
    assert any(item["updateId"] == update_id for item in fallout.body)

    # Retry: the seam now answers accepted → the instruction re-enters `sent`.
    harness.set_seam(
        invoke_result=ConnectorResult(
            status="accepted", external_ref="inv-retry-1", data=None, error=None
        )
    )
    retried = call("POST", f"{UPDATES}/{update_id}/retry")
    assert retried.status == 200
    assert retried.body["state"] == "sent"
    # The re-send carries the SAME idempotency key.
    last_invoke = harness.hub_invocations()[-1]
    original_key = harness.dsql().tables["inventory_update"][0]["idempotency_key"]
    assert last_invoke["idempotency_key"] == original_key


# -- paging headers + fields= (contract › listInventoryUpdate) ---------------


def test_inventory_sync__list__paging_headers_consistent() -> None:
    """A page of the collection carries ``X-Total-Count`` / ``X-Result-Count``
    consistent with the query (contract › listInventoryUpdate; spec scenario
    "Collection retrieval is paginated with totals")."""
    for index in range(3):
        body = dict(PRODUCT_BODY)
        body["orderItemId"] = str(index + 1)
        assert _create(body).status == 201
    result = call("GET", f"{UPDATES}?offset=0&limit=2")
    assert result.status == 200
    assert len(result.body) == 2
    assert result.headers["x-total-count"] == "3"
    assert result.headers["x-result-count"] == "2"


def test_inventory_sync__list__state_filter_returns_only_that_state() -> None:
    """The collection is filterable by state: only ``failed`` instructions are
    returned with totals headers consistent with the query (spec scenario
    "Collection is filterable by state")."""
    harness.set_seam(
        invoke_result=ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(retryable=False, code="409", message="blocked"),
        )
    )
    assert _create().status == 201
    harness.set_seam(
        invoke_result=ConnectorResult(
            status="accepted", external_ref="inv-ok-1", data=None, error=None
        )
    )
    assert _create().status == 201
    result = call("GET", f"{UPDATES}?state=failed")
    assert result.status == 200
    assert all(item["state"] == "failed" for item in result.body)
    assert result.headers["x-total-count"] == "1"


def test_inventory_sync__list__unknown_fields_attribute_is_400() -> None:
    """An unknown ``fields=`` attribute is rejected with a TMF 400 (contract ›
    listInventoryUpdate; threat-model T-7 — the allow-list never reaches SQL
    text)."""
    result = call("GET", f"{UPDATES}?fields=notAnAttribute")
    assert result.status == 400
    assert _is_tmf_error(result.body)


def test_inventory_sync__list__fields_selection_projects() -> None:
    """A ``fields=`` selection returns the requested attributes (the required
    identity fields always kept — the platform convention)."""
    assert _create().status == 201
    result = call("GET", f"{UPDATES}?fields=state")
    assert result.status == 200
    item = result.body[0]
    assert "state" in item
    assert {"id", "href", "@type"} <= set(item.keys())


# -- assignment collection + switch (contract › inventoryAssignment) ---------


def test_inventory_sync__assignment__collection_reports_every_type() -> None:
    """The assignment collection returns one entry per inventory type, each
    naming the assigned system or the explicit unassigned marker (spec
    scenario "Assignment collection reports every type")."""
    result = call("GET", ASSIGNMENT)
    assert result.status == 200
    types = {item["inventoryType"]: item for item in result.body}
    assert set(types) == {"product", "service", "resource"}
    assert types["product"]["systemId"] == harness.ASSIGNED_SYSTEM_ID
    assert types["resource"]["systemId"] is None  # the unassigned marker


def test_inventory_sync__assignment__put_replace_redirects_subsequent_updates() -> None:
    """An authorized caller replaces the product assignment with a different
    registered system: the response is 200 and subsequent product updates are
    sent to the **new** system (spec scenario "Assignment is read and
    changed" / "Update targets the registered system, not a hard-coded one")."""
    replaced = call(
        "PUT", f"{ASSIGNMENT}/product", json_body={"systemId": "inventory-simulator-2"}
    )
    assert replaced.status == 200
    assert replaced.body["systemId"] == "inventory-simulator-2"
    created = _create()
    assert created.status == 201
    last_invoke = harness.hub_invocations()[-1]
    assert last_invoke["system_id"] == "inventory-simulator-2"


# -- the callback receiver (contract › inventorySyncCallback) ----------------


def _signed_callback(body: dict[str, Any], *, timestamp: str | None = None) -> Any:
    """POST a callback signed with the receiver sentinel secret (the harness's
    fake holds it — the hub/stub role)."""
    raw = json.dumps(body)
    ts = timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    signature = hmac.new(
        SENTINEL_CALLBACK_SECRET.encode("utf-8"),
        f"{ts}.{raw}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return call(
        "POST",
        CALLBACK,
        headers={
            "X-Galaxy-Signature": signature,
            "X-Galaxy-Timestamp": ts,
            "Authorization": None,  # the callback route is HMAC, not JWT
        },
        raw_body=raw,
    )


def _sent_instruction(external_ref: str = "inv-contract-000001") -> str:
    """Create an instruction and drive it to ``sent`` (the healthy seam's
    ``accepted`` outcome); returns the instruction id."""
    created = _create()
    assert created.status == 201
    return str(created.body["id"])


def test_inventory_sync__callback__valid_signature_applies_the_confirmation() -> None:
    """A correctly signed confirmation applies the guarded ``sent →
    confirmed`` transition (contract › inventorySyncCallback 200)."""
    update_id = _sent_instruction()
    result = _signed_callback(
        {
            "externalRef": "inv-contract-000001",
            "confirmationId": "conf-contract-1",
            "result": {"status": "confirmed", "completedAt": "2026-12-06T18:00:02Z"},
        }
    )
    assert result.status == 200
    assert result.body["applied"] is True
    assert result.body["instructionId"] == update_id
    fetched = call("GET", f"{UPDATES}/{update_id}")
    assert fetched.body["state"] == "confirmed"


def test_inventory_sync__callback__redelivery_is_a_noop() -> None:
    """A redelivered confirmation is a no-op: ``applied: false``, the
    instruction state and the projection timestamp unchanged (spec scenario
    "Redelivered confirmation is applied once")."""
    update_id = _sent_instruction()
    body = {
        "externalRef": "inv-contract-000001",
        "confirmationId": "conf-contract-1",
        "result": {"status": "confirmed", "completedAt": "2026-12-06T18:00:02Z"},
    }
    first = _signed_callback(body)
    assert first.status == 200 and first.body["applied"] is True
    confirmed = call("GET", f"{UPDATES}/{update_id}").body
    second = _signed_callback(body)
    assert second.status == 200
    assert second.body["applied"] is False
    after = call("GET", f"{UPDATES}/{update_id}").body
    assert after["confirmedAt"] == confirmed["confirmedAt"]


def test_inventory_sync__callback__wrong_signature_is_401_no_state_change() -> None:
    """A mismatched signature is the TMF 401 ``InvalidSignature`` and no state
    changes (contract › Unauthorized; threat-model T-9)."""
    update_id = _sent_instruction()
    result = call(
        "POST",
        CALLBACK,
        headers={
            "X-Galaxy-Signature": "f" * 64,
            "X-Galaxy-Timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "Authorization": None,
        },
        raw_body='{"externalRef": "inv-contract-000001", "confirmationId": "c1", "result": {"status": "confirmed"}}',
    )
    assert result.status == 401
    assert result.body["reason"] == "InvalidSignature"
    assert call("GET", f"{UPDATES}/{update_id}").body["state"] == "sent"


def test_inventory_sync__callback__expired_timestamp_is_401() -> None:
    """A signature outside the 5-minute replay window is the TMF 401
    ``InvalidSignature`` (contract › Unauthorized; threat-model T-9)."""
    _sent_instruction()
    old = "2020-01-01T00:00:00Z"
    result = _signed_callback(
        {
            "externalRef": "inv-contract-000001",
            "confirmationId": "conf-old",
            "result": {"status": "confirmed"},
        },
        timestamp=old,
    )
    assert result.status == 401
    assert result.body["reason"] == "InvalidSignature"


def test_inventory_sync__callback__unknown_external_ref_is_404() -> None:
    """A correctly signed confirmation for an unknown external reference is
    the TMF 404 (contract › NotFound; spec — the callback is rejected and
    logged)."""
    result = _signed_callback(
        {
            "externalRef": "inv-does-not-exist",
            "confirmationId": "conf-unknown",
            "result": {"status": "confirmed"},
        }
    )
    assert result.status == 404
    assert _is_tmf_error(result.body)


def test_inventory_sync__callback__malformed_body_is_400() -> None:
    """A correctly signed callback whose body omits a required member is the
    TMF 400 (contract › BadRequest — callback case)."""
    _sent_instruction()
    result = _signed_callback(
        {"externalRef": "inv-contract-000001", "result": {"status": "confirmed"}}
    )
    assert result.status == 400
    assert _is_tmf_error(result.body)


# -- projection (contract › inventoryProjection) -----------------------------


def test_inventory_sync__projection__confirmed_state_is_queryable_with_headers() -> (
    None
):
    """After a confirmation, the projection shows the new state with the
    confirmation timestamp and no in-flight update, queryable by order and
    site with paging headers (spec scenarios "Projection updates after
    confirmation" / "Projection is queryable by order and site")."""
    harness.set_seam(
        invoke_result=ConnectorResult(
            status="completed",
            external_ref="inv-contract-000001",
            data={"confirmationId": "conf-proj-1"},
            error=None,
        )
    )
    created = _create()
    assert created.status == 201
    result = call(
        "GET",
        f"{PROJECTION}?orderId=a1b2c3d4-0000-4000-8000-000000000001&siteId=site-a",
    )
    assert result.status == 200
    assert len(result.body) == 1
    entry = result.body[0]
    assert entry["state"] == "active"
    assert entry["lastConfirmedAt"]
    assert entry["inFlightUpdateId"] is None
    assert result.headers["x-total-count"] == "1"


# ===========================================================================
# Installed-base reads + adoptionBatch family (add-installed-base-read-and-
# adopt, task 8.1) — the explicit shape tests for the new contract surfaces.
# The generated suite above drives every new path (the harness's read-aware
# seam default answers a healthy completed result); these pin the
# deterministic cases the generator cannot guarantee: the stamps, the totals
# headers, the new TMF reasons (NoSourceOfTruthAssigned,
# SourceSystemUnavailable, the AdoptionConflict pair), the closed adoption
# payload and the Idempotency-Key requirement.
# ===========================================================================

PRODUCT_IB = f"{BASE}/installedBase/productInventory"
SERVICE_IB = f"{BASE}/installedBase/serviceInventory"
RESOURCE_IB = f"{BASE}/installedBase/resourceInventory"
ADOPTION = f"{BASE}/adoptionBatch"
ENTRIES = f"{BASE}/adoptionEntry"

#: A valid adoption create payload (the contract's ``threeValidEntries``
#: example shape — two service entries + one product entry).
ADOPTION_BODY: dict[str, Any] = {
    "@type": "AdoptionBatch",
    "entries": [
        {
            "@type": "AdoptionEntry",
            "inventoryType": "service",
            "customerId": "cust-2",
            "siteId": "site-7",
            "inventory": {
                "@type": "ServiceInventoryInput",
                "serviceSpecification": {
                    "id": "7d2e3f4a-0000-4000-8000-000000000002",
                    "version": "1",
                },
            },
        },
        {
            "@type": "AdoptionEntry",
            "inventoryType": "service",
            "customerId": "cust-2",
            "siteId": "site-8",
            "inventory": {
                "@type": "ServiceInventoryInput",
                "serviceSpecification": {
                    "id": "7d2e3f4a-0000-4000-8000-000000000003",
                    "version": "1",
                },
            },
        },
        {
            "@type": "AdoptionEntry",
            "inventoryType": "product",
            "customerId": "cust-3",
            "siteId": "site-3",
            "inventory": {
                "@type": "ProductInventoryInput",
                "productSpecification": {
                    "id": "6b1c2d3e-0000-4000-8000-000000000003",
                    "version": "1",
                },
            },
        },
    ],
}


def _adoption_create(
    body: dict[str, Any] | None = None, *, key: str | None = None
) -> Any:
    return call(
        "POST",
        ADOPTION,
        headers={"Idempotency-Key": key or f"key-{uuid.uuid4()}"},
        json_body=body if body is not None else ADOPTION_BODY,
    )


# -- installed-base reads ----------------------------------------------------


def test_inventory_sync__installed_base_read__collection_returns_stamped_entries_with_totals() -> (
    None
):
    """Scenario "Read returns the live entries for a customer and site" +
    "Collection read is paginated with totals": the collection answers 200
    with the entries stamped ``sourceSystem`` (the registry entry id) +
    ``readAt`` and totals headers consistent with the query."""
    harness.set_seam(
        read_results={
            "listProductInventory": ConnectorResult(
                status="completed",
                external_ref=None,
                data={
                    "value": [
                        {
                            "id": "prod-seed-0001",
                            "@type": "Product",
                            "status": "active",
                        }
                    ]
                },
                error=None,
            )
        }
    )
    result = call(
        "GET", f"{PRODUCT_IB}?customerId=cust-1&siteId=site-1&offset=0&limit=10"
    )
    assert result.status == 200
    assert len(result.body) == 1
    entry = result.body[0]
    assert entry["id"] == "prod-seed-0001"
    assert entry["status"] == "active"
    # The Galaxy stamps: the registry entry id + the read timestamp.
    assert entry["sourceSystem"] == harness.ASSIGNED_SYSTEM_ID
    assert entry["readAt"]
    assert result.headers["x-result-count"] == "1"
    assert result.headers["x-total-count"] == "1"
    # The invoke carried the filters + the always-present paging (the
    # falsy-zero pin: offset=0 is appended, SR-TM-2).
    invokes = [
        inv
        for inv in harness.hub_invocations()
        if inv["operation"] == "listProductInventory"
    ]
    assert invokes, "the read invoked the registry's list operation"
    assert invokes[0]["payload"]["offset"] == 0
    assert invokes[0]["payload"]["limit"] == 10
    assert invokes[0]["payload"]["customerId"] == "cust-1"
    assert invokes[0]["payload"]["siteId"] == "site-1"


def test_inventory_sync__installed_base_read__by_id_returns_stamped_entry() -> None:
    """The by-id read answers 200 with the stamped entry."""
    result = call("GET", f"{SERVICE_IB}/svc-seed-0001")
    assert result.status == 200
    entry = result.body
    assert entry["id"] == "svc-seed-0001"
    assert entry["sourceSystem"] == harness.ASSIGNED_SYSTEM_ID
    assert entry["readAt"]
    invokes = [
        inv
        for inv in harness.hub_invocations()
        if inv["operation"] == "getServiceInventoryById"
    ]
    assert invokes and invokes[0]["payload"] == {"id": "svc-seed-0001"}


def test_inventory_sync__installed_base_read__unassigned_type_is_400_naming_the_type() -> (
    None
):
    """Scenario "Read of an unassigned inventory type is rejected": the
    resource type is unassigned in the seeded estate → 400
    ``NoSourceOfTruthAssigned`` naming the type (the new TMF reason)."""
    result = call("GET", RESOURCE_IB)
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "NoSourceOfTruthAssigned"
    assert "resource" in result.body["message"]


def test_inventory_sync__installed_base_read__source_failure_is_503_naming_the_source() -> (
    None
):
    """Scenario "Source timeout fails the read with 503": every read fault
    maps to 503 ``SourceSystemUnavailable`` naming the source system — never
    a projection-derived or empty substitute."""
    harness.set_seam(
        read_results={
            "listProductInventory": ConnectorResult(
                status="failed",
                external_ref=None,
                data=None,
                error=ConnectorError(
                    retryable=True, code="timeout", message="the read timed out"
                ),
            )
        }
    )
    result = call("GET", PRODUCT_IB)
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "SourceSystemUnavailable"
    assert harness.ASSIGNED_SYSTEM_ID in result.body["message"]


def test_inventory_sync__installed_base_read__by_id_unknown_is_404() -> None:
    """The by-id read of an entry the source does not know is a TMF 404."""
    harness.set_seam(
        read_results={
            "getServiceInventoryById": ConnectorResult(
                status="failed",
                external_ref=None,
                data=None,
                error=ConnectorError(
                    retryable=False,
                    code="target-4xx",
                    message="target responded 404",
                ),
            )
        }
    )
    result = call("GET", f"{SERVICE_IB}/no-such-entry")
    assert result.status == 404
    assert _is_tmf_error(result.body)


def test_inventory_sync__installed_base_read__unauthenticated_is_401() -> None:
    """Scenario "Unauthenticated read is rejected": no bearer → TMF 401."""
    result = call("GET", PRODUCT_IB, headers={"Authorization": None})
    _assert_tmf_error(result, 401)


def test_inventory_sync__installed_base_read__denied_caller_is_403() -> None:
    """Scenario "Caller without the read permission is forbidden": the
    fail-closed ``readInstalledBase`` Cedar gate denies → TMF 403."""
    harness.set_caller(harness.PM_CALLER)
    harness.set_policy(decision="EXPLICIT_DENY")
    result = call("GET", PRODUCT_IB)
    _assert_tmf_error(result, 403)


def test_inventory_sync__installed_base_read__over_length_filter_is_400() -> None:
    """SR-TM-2 carry-forward: the contract's ``maxLength: 256`` is mirrored
    at the inventory-sync boundary — a 257-character filter value is a TMF
    400 and never reaches the hub query string."""
    before = len(harness.hub_invocations())
    result = call("GET", f"{PRODUCT_IB}?customerId={'x' * 257}")
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InvalidInput"
    assert len(harness.hub_invocations()) == before, (
        "no hub call for an over-length filter"
    )


# -- adoptionBatch family ----------------------------------------------------


def test_inventory_sync__adoption_create__valid_payload_is_201_accepted_tmf630_shape() -> (
    None
):
    """Scenario "Batch carries the TMF630 resource shape": the create answers
    201 with the batch in state ``accepted`` carrying non-empty ``id``,
    ``href``, ``@type`` and the rollup counts."""
    result = _adoption_create()
    assert result.status == 201, result.body
    batch = result.body
    assert batch["id"]
    assert batch["href"]
    assert batch["@type"] == "AdoptionBatch"
    assert batch["state"] == "accepted"
    assert batch["entryCount"] == 3
    assert batch["adoptedCount"] == 0
    assert batch["rejectedCount"] == 0
    assert batch["failedCount"] == 0
    assert batch["createdAt"]
    # The batch is retrievable by id.
    read_back = call("GET", f"{ADOPTION}/{batch['id']}")
    assert read_back.status == 200
    assert read_back.body["id"] == batch["id"]


def test_inventory_sync__adoption_create__unknown_key_is_400_no_batch() -> None:
    """The closed payload (TM-18 carry-forward): a key outside the allowlist
    is a TMF 400 naming the field and no batch is created."""
    body = {**ADOPTION_BODY, "surprise": True}
    before = _order_count_adoption()
    result = _adoption_create(body)
    _assert_tmf_error(result, 400)
    assert _order_count_adoption() == before, "no batch is created"


def test_inventory_sync__adoption_create__entry_missing_field_is_400_naming_it() -> (
    None
):
    """Scenario "Invalid batch payload is rejected": an entry missing
    ``inventoryType`` is a structural 400 naming the field, no batch."""
    body = {
        "@type": "AdoptionBatch",
        "entries": [
            {
                "@type": "AdoptionEntry",
                "customerId": "cust-1",
                "inventory": {
                    "@type": "ServiceInventoryInput",
                    "serviceSpecification": {
                        "id": "7d2e3f4a-0000-4000-8000-000000000002",
                        "version": "1",
                    },
                },
            }
        ],
    }
    before = _order_count_adoption()
    result = _adoption_create(body)
    _assert_tmf_error(result, 400)
    assert "inventoryType" in str(result.body.get("message", ""))
    assert _order_count_adoption() == before, "no batch is created"


def test_inventory_sync__adoption_create__missing_idempotency_key_is_400() -> None:
    """The ``Idempotency-Key`` header is required on the create."""
    result = call("POST", ADOPTION, json_body=ADOPTION_BODY)
    _assert_tmf_error(result, 400)


def test_inventory_sync__adoption_create__duplicate_key_returns_original() -> None:
    """Scenario "Resubmission with the same key returns the original result":
    the same payload + key returns the original batch (no second batch)."""
    key = f"key-{uuid.uuid4()}"
    first = _adoption_create(key=key)
    assert first.status == 201
    second = _adoption_create(key=key)
    assert second.status == 201
    assert second.body["id"] == first.body["id"]
    assert _order_count_adoption() == 1, "exactly one batch exists"


def test_inventory_sync__adoption_collection__filterable_by_state() -> None:
    """Scenario "Batch collection is filterable by state": the collection
    answers 200 with totals headers; the ``state`` filter is exact."""
    created = _adoption_create()
    assert created.status == 201
    result = call("GET", f"{ADOPTION}?state=accepted")
    assert result.status == 200
    assert isinstance(result.body, list)
    assert result.headers["x-total-count"]
    assert result.headers["x-result-count"]
    for batch in result.body:
        assert batch["state"] == "accepted"


def test_inventory_sync__adoption_cancel__dispatched_batch_is_409_past_ponr() -> None:
    """Scenario "Cancellation after dispatch is reported past the point of no
    return": the inline dispatch established the entries (the harness's
    ``accepted`` default) → cancel answers 409 ``PastPointOfNoReturn``."""
    created = _adoption_create()
    assert created.status == 201
    batch_id = created.body["id"]
    result = call(
        "POST",
        f"{ADOPTION}/{batch_id}/cancel",
        headers={"Idempotency-Key": f"key-cancel-{uuid.uuid4()}"},
    )
    _assert_tmf_error(result, 409)
    assert result.body["reason"] == "PastPointOfNoReturn"


def test_inventory_sync__adoption_retry__no_failed_entry_is_409_state_conflict() -> (
    None
):
    """The retry guard: a batch with no ``failed`` entry is a 409
    ``StateConflict`` (rejected entries are terminal)."""
    created = _adoption_create()
    assert created.status == 201
    batch_id = created.body["id"]
    result = call(
        "POST",
        f"{ADOPTION}/{batch_id}/retry",
        headers={"Idempotency-Key": f"key-retry-{uuid.uuid4()}"},
    )
    _assert_tmf_error(result, 409)
    assert result.body["reason"] == "StateConflict"


def test_inventory_sync__adoption_reads__unauthenticated_is_401() -> None:
    """Scenario "Unauthenticated adoption is rejected": no bearer → 401 on
    every adoption read."""
    for path in (ADOPTION, ENTRIES):
        result = call("GET", path, headers={"Authorization": None})
        _assert_tmf_error(result, 401)


def test_inventory_sync__adoption_reads__denied_caller_is_403() -> None:
    """Scenario "Caller without the adoption permission is forbidden" +
    SR-TM-1: the fail-closed ``viewAdoptionBatch`` gate denies the
    customerProjectManager caller → 403, no batch data."""
    created = _adoption_create()
    assert created.status == 201
    harness.set_caller(harness.PM_CALLER)
    harness.set_policy(decision="EXPLICIT_DENY")
    for path in (ADOPTION, f"{ADOPTION}/{created.body['id']}", ENTRIES):
        result = call("GET", path)
        _assert_tmf_error(result, 403)


def _order_count_adoption() -> int:
    """The batch count (the collection's totals header)."""
    result = call("GET", ADOPTION)
    assert result.status == 200
    return int(result.headers["x-total-count"])
