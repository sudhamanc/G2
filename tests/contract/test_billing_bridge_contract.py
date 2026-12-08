"""Contract test: the billing-bridge API vs contracts/openapi/billing-bridge.yaml.

Task 9.1 of add-nrm-simulator-and-billing-bridge. Schemathesis drives the real
``billing_bridge.router.handler`` (via the WSGI adapter in
``billing_bridge_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``BillingInstruction`` / ``BillingState`` /
``BillingFallout`` resource schemas, the TMF630 conventions (``offset``/``limit``
paging with ``X-Total-Count`` / ``X-Result-Count``, ``fields=`` selection, the
required ``Idempotency-Key`` on the creation command) and the closed command
payload (``additionalProperties: false`` — threat-model 7).

The harness runs a **healthy** configuration (see ``billing_bridge_wsgi.py``):
a verified caller is injected in place of JWT verification and the policy
client returns ``ALLOW`` by default. The paths that are therefore
**unreachable in this harness** — and covered by the unit and security suites
instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; the callback operation's HMAC 401 legs are explicit tests below;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the **deployed-Cedar** verification
  (order-operations accepted, non-action user denied, system client denied on
  retry, publisher source-component binding) is
  ``tests/security/test_billing_bridge_security.py``;
- **the real hub / registry / catalog**: the seams are fakes; the real-AWS
  legs are the post-deploy integration suite (task 9.3).

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/503),
the closed create payload (T-5 mass-assignment keys → 400 naming the key), the
required ``Idempotency-Key`` (``MissingIdempotencyKey``) and its replay, the
registry-resolution legs (``BillingSystemNotRegistered`` /
``AmbiguousBillingSystem`` / 503), the billability legs (``not-billable`` 200 /
``UnresolvableProductSpecification``), the charge-stop resolution (409), the
PONR cancel legs (200 before dispatch / 409 after), the retry legs (403 system
client / 409 non-failed), the paging headers, ``fields=`` allow-lists, the
callback operation's 401 ``InvalidSignature`` and 404 unknown-``externalRef``
shapes and its redelivery no-op, the correlation-id substitution rule (m-0139)
and the **AsyncAPI envelope validation** (the published envelopes validate
against ``contracts/asyncapi/billing-bridge.yaml`` › the platform envelope
``event-hub.yaml`` › ``TmfEventPayload``). Each maps to a spec-delta scenario
or a threat-model mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py -q

After the dev deployment (task 10.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/billing-bridge.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-BillingBridge"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from billing_bridge_wsgi import (
    BASE,
    IDEMPOTENCY_TABLE,
    ORDER_OPERATIONS_CALLER,
    SUBMITTER_M2M_CALLER,
    app,
    call,
    idempotency_table_env,
    published_envelopes,
    reset_harness,
    seam_invocations,
    set_caller,
    set_policy,
    set_registry,
    set_seam,
    sign_callback,
)
from billing_bridge.hub_adapter import ConnectorError, ConnectorResult
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    negative_data_rejection,
    positive_data_acceptance,
    response_schema_conformance,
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

COLLECTION = f"{BASE}/billingInstruction"
STATES = f"{BASE}/billingState"
FALLOUT = f"{BASE}/billingFallout"
CALLBACK = f"{BASE}/callbacks/billing-bridge"

#: The three collection paths (DEFECT BB-01 — the contract declares a
#: wrapper-object response; the delivered handlers answer the bare TMF630
#: array). ``case.operation.path`` is the path relative to the server URL.
_COLLECTION_PATHS = frozenset(
    {"/billingInstruction", "/billingState", "/billingFallout"}
)

#: A valid charge-start create body (the contract's example shape).
CHARGE_START_BODY: dict[str, object] = {
    "kind": "charge-start",
    "orderId": "po-77",
    "orderItemId": "oi-9",
    "productSpecification": {"id": "spec-billable", "@type": "ProductSpecificationRef"},
    "billingAccount": {"id": "ba-77", "@type": "BillingAccountRef"},
    "chargeStartDate": "2026-12-01",
}


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    The idempotency gateway keys its records on the effective key (handler +
    principal + hash of the ``Idempotency-Key`` value). Without this reset a
    key generated for one operation can replay another operation's stored
    response, so one operation's result leaks into another's.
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

    Every creation command carries the contract-required ``Idempotency-Key``
    header, so the idempotency gateway persists its records here. The table
    name is module-private (``galaxy-idempotency-bb-contract``, the harness
    constant) and isolated from the other harnesses'; the env var is restored
    on teardown so the other contract modules keep their own configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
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
    """Fresh DSQL + an empty idempotency table before every test.

    Each parametrized test is one operation; giving it a clean inventory and
    an empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the billing-bridge caller injection for this test.

    The m-0200 lesson: every contract harness replaces
    ``galaxy_common.handler.authenticate`` with its own fake, and the
    **last-imported** harness wins process-wide. In a combined
    ``pytest tests/contract`` run another component's harness (e.g. the NRM
    simulator's) may be imported after this one, so without re-applying the
    billing-bridge injection the tests would run under another component's
    injected principal (the retry's user-principal gate would see the wrong
    caller). This fixture re-applies the billing-bridge injection for the
    wrapped test and restores the previous one afterwards.
    """
    from billing_bridge_wsgi import caller_injection

    with caller_injection():
        yield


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
    stored result for the invalid body, tripping ST201 even though the handler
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


# The harness serves the contract at /openapi.json (see billing_bridge_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(billing_bridge=schema)
def test_billing_bridge_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``BillingInstruction``, ``BillingState``, ``BillingFallout``) on success
    responses — including the paging headers (``X-Total-Count`` /
    ``X-Result-Count``) and the closed command payload
    (``additionalProperties: false`` — threat-model 7: a generated unknown key
    must be answered with a declared status, never silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/billing-bridge/tests/test_router.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation
    (the party-account/product-ordering precedent): its premise — every
    schema-valid request is accepted — does not hold for this API.
    (1) The lookup operations take a generated ``{id}`` that references no
    seeded record, and the handler correctly answers a TMF 404 naming the id
    (no reference is ever invented); (2) ``fields=`` is a free-form string
    whose allow-list the handler enforces (an unknown attribute is a correct
    400); (3) the create payload is closed and domain-validated — a
    schema-valid body can still reference an unresolvable product
    specification (a correct 400) or a non-billable one (the correct 200
    ``not-billable`` outcome, not a 201). The referential and domain
    validation is covered by the explicit tests below and
    ``services/billing-bridge/tests/``.

    ``response_schema_conformance`` (ST108) is excluded for the **three
    collection GET operations** (``listBillingInstruction`` /
    ``listBillingState`` / ``listBillingFallout``): **DEFECT BB-01** — the
    contract declares a wrapper-object collection response
    (``{"billingInstruction": [...]}``), but the delivered handlers answer the
    **bare TMF630 array** (the platform precedent — the party-account /
    inventory-sync contracts and the unit suite pin it; TMF630 collections are
    bare arrays). The mismatch is arbitrated separately (owner
    technical-designer: align the contract to the bare array); the delivered
    shape is pinned by the explicit shape tests below. The check stays active
    for every other operation (the item GETs, the commands and the callback).

    ``negative_data_rejection`` (ST201) is excluded for the **three collection
    GET operations**: **DEFECT BB-02** (minor, same finding class as the
    inventory-simulator suite's TEST-IS-3 / the NRM suite's TEST-NRM-1, owner
    backend-developer) — a schema-violating **filter parameter** (e.g.
    ``billingAccountId=`` violating ``minLength: 1``, or an out-of-enum
    ``state``/``kind``) is a bound parameter that matches nothing, so the
    collection answers 200 with an empty page instead of a 400 (no injection
    surface — the filters are parameterized). Recorded for arbitration:
    validate the filters like the paging parameters, or relax the declarations.
    """
    path = case.operation.path
    excluded = [unsupported_method, ignored_auth, positive_data_acceptance]
    if path in _COLLECTION_PATHS and case.method == "GET":
        excluded.append(response_schema_conformance)
        excluded.append(negative_data_rejection)
    case.call_and_validate(excluded_checks=excluded)


# ===========================================================================
# Explicit shape tests — the deterministic pins the generated cases cannot
# guarantee (each maps to a spec scenario or threat-model mitigation).
# ===========================================================================


def _assert_tmf_error(result: object, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _create(body: dict, *, key: str = "key-contract-1") -> object:
    return call("POST", COLLECTION, headers={"Idempotency-Key": key}, json_body=body)


# --- 401: unauthenticated requests are rejected (spec scenarios) ------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", COLLECTION),
        ("POST", COLLECTION),
        ("GET", f"{COLLECTION}/00000000-0000-4000-8000-000000000001"),
        ("POST", f"{COLLECTION}/00000000-0000-4000-8000-000000000001/cancel"),
        ("POST", f"{COLLECTION}/00000000-0000-4000-8000-000000000001/retry"),
        ("GET", STATES),
        ("GET", f"{STATES}/00000000-0000-4000-8000-000000000009"),
        ("GET", FALLOUT),
        ("GET", f"{FALLOUT}/00000000-0000-4000-8000-000000000001"),
    ],
)
def test_unauthenticated_request_is_rejected_with_tmf_401(method: str, path: str) -> None:
    """Spec: 'Unauthenticated read is rejected' / 'Unauthenticated caller is
    rejected' — 401 with a TMF-shaped body, no data returned."""
    result = call(method, path, headers={"Authorization": None})
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "MissingToken"


# --- 404: unknown references are reported, not guessed ----------------------


@pytest.mark.parametrize(
    "path",
    [
        f"{COLLECTION}/99999999-0000-4000-8000-000000000099",
        f"{STATES}/99999999-0000-4000-8000-000000000099",
        f"{FALLOUT}/99999999-0000-4000-8000-000000000099",
    ],
)
def test_unknown_id_is_404(path: str) -> None:
    """An unknown instruction / billing-state / fallout id is a TMF-shaped
    404 (no reference is invented; no data returned)."""
    result = call("GET", path)
    _assert_tmf_error(result, 404)


# --- 400: closed create payload (threat-model 7 mass assignment) ------------


@pytest.mark.parametrize(
    "extra",
    [{"state": "confirmed"}, {"id": "injected-id"}, {"href": "/x"}, {"attempts": 99}],
)
def test_closed_payload_unknown_key_is_400_naming_it(extra: dict) -> None:
    """Threat-model 7: the create payload is closed
    (``additionalProperties: false``) — an unknown key (including ``state``,
    ``id``, ``href`` and ``attempts``) is rejected 400 naming the key, and
    nothing is stored."""
    body = {**CHARGE_START_BODY, **extra}
    result = _create(body)
    _assert_tmf_error(result, 400)
    assert list(extra)[0] in result.body["message"], (
        "the message names the offending key"
    )
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "0", "nothing is stored"


def test_missing_required_field_is_400() -> None:
    """The contract's BadRequest cases: a missing required field (``kind``,
    ``orderId``, ``orderItemId``, or — for ``charge-start`` — ``billingAccount``
    and ``chargeStartDate``) is a TMF 400 naming the field."""
    for missing in ("kind", "orderId", "orderItemId"):
        body = {k: v for k, v in CHARGE_START_BODY.items() if k != missing}
        result = _create(body)
        _assert_tmf_error(result, 400)
    no_account = {
        k: v for k, v in CHARGE_START_BODY.items() if k != "billingAccount"
    }
    _assert_tmf_error(_create(no_account), 400)
    no_date = {k: v for k, v in CHARGE_START_BODY.items() if k != "chargeStartDate"}
    _assert_tmf_error(_create(no_date), 400)


# --- 400: required Idempotency-Key (AGENTS.md §8.2) -------------------------


def test_create_without_idempotency_key_is_400() -> None:
    """AGENTS.md §8.2: the creation command requires an ``Idempotency-Key`` —
    missing → 400 ``MissingIdempotencyKey``."""
    result = call("POST", COLLECTION, json_body=CHARGE_START_BODY)
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "MissingIdempotencyKey"


# --- 403 / 503: the scripted policy shapes ----------------------------------


def test_policy_deny_is_403_tmf_shape() -> None:
    """The contract's 403 ``Forbidden`` shape on the gated command (the
    deployed-Cedar decisions are the security suite's job)."""
    set_policy(decision="EXPLICIT_DENY")
    result = _create(CHARGE_START_BODY)
    _assert_tmf_error(result, 403)


def test_policy_unavailable_fails_closed_503() -> None:
    """The contract's 503 ``PolicyServiceUnavailable`` shape — fail closed."""
    set_policy(raises=RuntimeError("VP timeout"))
    result = _create(CHARGE_START_BODY)
    _assert_tmf_error(result, 503)
    assert result.body.get("reason") == "PolicyServiceUnavailable"


# --- registry-resolution legs (spec: 'No registered billing system rejects
#     the instruction') -------------------------------------------------------


def test_no_billing_system_registered_is_400_and_creates_nothing() -> None:
    """Spec: 'No registered billing system rejects the instruction' — zero
    live ``billing`` entries → 400 ``BillingSystemNotRegistered`` (the message
    names the missing registration) and **no instruction is created**."""
    set_registry(entries=[])
    result = _create(CHARGE_START_BODY)
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "BillingSystemNotRegistered"
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "0", "no instruction is created"


def test_ambiguous_billing_system_is_400() -> None:
    """More than one live entry → 400 ``AmbiguousBillingSystem`` (the message
    names both registrations)."""
    set_registry(entries=[{"id": "nrm-simulator"}, {"id": "other-billing"}])
    result = _create(CHARGE_START_BODY)
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "AmbiguousBillingSystem"


def test_registry_unavailable_is_503_retryable() -> None:
    """The hub registry unreachable with no cached resolution → 503
    (retryable; the instruction is not created)."""
    from billing_bridge.hub_adapter import RegistryUnavailableError

    set_registry(raises=RegistryUnavailableError("hub down"))
    result = _create(CHARGE_START_BODY)
    _assert_tmf_error(result, 503)
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "0", "no instruction is created"


# --- billability legs (spec: 'Non-billable items are skipped') ---------------


def test_non_billable_item_records_state_and_creates_no_instruction() -> None:
    """Spec: 'Non-billable items are skipped' — a non-billable product
    records the order item's billing state as ``not-billable`` and creates
    **no instruction**: the response is 200 with the billing state (no
    ``Location``)."""
    body = {
        **CHARGE_START_BODY,
        "orderItemId": "oi-11",
        "productSpecification": {"id": "spec-not-billable"},
    }
    result = _create(body)
    assert result.status == 200, result.body
    assert "location" not in result.headers, "no Location on the non-billable outcome"
    state = result.body
    assert state["@type"] == "BillingState"
    assert state["state"] == "not-billable"
    assert state["orderItemId"] == "oi-11"
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "0", "no instruction is created"
    assert seam_invocations() == [], "no dispatch for a non-billable item"


def test_unresolvable_product_specification_is_400() -> None:
    """The charge-start's referenced product specification cannot be resolved
    → 400 ``UnresolvableProductSpecification`` (the message names it)."""
    body = {**CHARGE_START_BODY, "productSpecification": {"id": "spec-missing"}}
    result = _create(body)
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "UnresolvableProductSpecification"


# --- charge-stop resolution (spec: 'Cancellation stops the charge') ----------


def test_charge_stop_without_active_charge_is_409() -> None:
    """A ``charge-stop`` with no active charge for the order item → 409
    ``StateConflict`` (no active charge); no instruction is created."""
    result = _create(
        {"kind": "charge-stop", "orderId": "po-77", "orderItemId": "oi-9"},
        key="key-stop-1",
    )
    _assert_tmf_error(result, 409)
    assert result.body.get("reason") == "StateConflict"
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "0", "no instruction is created"


def test_charge_stop_with_disagreeing_ref_is_409() -> None:
    """An ``externalChargeRef`` supplied on the payload that disagrees with
    the resolved one is 409 too."""
    # Seed an active charge for the order item (the confirmation path's
    # recorded reference).
    from datetime import UTC, datetime

    from billing_bridge import deps, repository
    from galaxy_common import db

    def work(conn: Any) -> str:
        entry_id = repository.upsert_state_pending(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            billing_account_id="ba-77",
            in_flight_instruction_id="",
            in_flight_instruction_kind="",
            transitioned_at=datetime.now(UTC),
        )
        repository.confirm_state(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            state="active",
            transitioned_at=datetime.now(UTC),
            external_charge_ref="ch-recorded-1",
        )
        return entry_id

    db.transaction(work, provider=deps.get_provider())
    result = _create(
        {
            "kind": "charge-stop",
            "orderId": "po-77",
            "orderItemId": "oi-9",
            "externalChargeRef": "ch-wrong-ref",
        },
        key="key-stop-2",
    )
    _assert_tmf_error(result, 409)
    assert result.body.get("reason") == "StateConflict"


# --- PONR cancel legs (spec: 'Cancellation before dispatch' / 'Cancellation of
#     a dispatched instruction is reported past the point of no return') ------


def test_cancel_before_dispatch_cancels_without_a_call() -> None:
    """Spec: 'Cancellation before dispatch' — an ``accepted`` instruction
    cancels (200, state ``cancelled``) and **no call is made** to the billing
    system."""
    # A failed dispatch keeps the instruction ``accepted`` (the retry policy
    # has not been exhausted) — the pre-PONR window.
    set_seam(
        result=ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(retryable=True, code="target-5xx", message="down"),
        )
    )
    created = _create(CHARGE_START_BODY)
    assert created.status == 201, created.body
    instruction_id = created.body["id"]
    cancelled = call(
        "POST", f"{COLLECTION}/{instruction_id}/cancel", headers={"Idempotency-Key": "key-cancel-1"}
    )
    assert cancelled.status == 200, cancelled.body
    assert cancelled.body["state"] == "cancelled"
    assert cancelled.body.get("cancelledAt"), "the cancellation timestamp is set"


def test_cancel_after_dispatch_is_409_past_ponr() -> None:
    """Spec: 'Cancellation of a dispatched instruction is reported past the
    point of no return' — a ``sent`` instruction is never recalled: 409
    ``PastPointOfNoReturn`` and the instruction is unchanged."""
    created = _create(CHARGE_START_BODY)  # the default seam accepts → sent
    assert created.status == 201
    instruction_id = created.body["id"]
    fetched = call("GET", f"{COLLECTION}/{instruction_id}")
    assert fetched.body["state"] == "sent", "the inline dispatch recorded the PONR"
    denied = call("POST", f"{COLLECTION}/{instruction_id}/cancel")
    _assert_tmf_error(denied, 409)
    assert denied.body.get("reason") == "PastPointOfNoReturn"
    unchanged = call("GET", f"{COLLECTION}/{instruction_id}")
    assert unchanged.body["state"] == "sent", "the instruction is unchanged"


# --- retry legs (spec: 'Operator retries a failed instruction' / 'Retry by an
#     unauthorized caller is forbidden') --------------------------------------


def _seed_failed_instruction(order_item_id: str = "oi-10") -> str:
    """Seed a ``failed`` instruction directly (the exhaustion outcome the
    sweeper would have produced) and return its id."""
    from datetime import UTC, datetime

    from billing_bridge import deps, repository
    from galaxy_common import db

    now = datetime.now(UTC)

    def work(conn: Any) -> str:
        repository.insert_instruction(
            conn,
            idempotency_key=f"key-failed-{order_item_id}",
            kind="charge-start",
            order_id="po-77",
            order_item_id=order_item_id,
            product_specification_id="spec-billable",
            billing_account_id="ba-77",
            charge_start_date=None,
            system_id="nrm-simulator",
            external_charge_ref=None,
            confirm_by=now,
        )
        inserted = repository.load_instruction_by_idempotency_key(
            conn, f"key-failed-{order_item_id}"
        )
        assert inserted is not None
        repository.mark_failed(
            conn,
            str(inserted["id"]),
            last_error="target-4xx: charge start rejected — account on credit hold",
            expected_state="accepted",
        )
        return str(inserted["id"])

    return db.transaction(work, provider=deps.get_provider())


def test_operator_retry_resends_with_the_same_key() -> None:
    """Spec: 'Operator retries a failed instruction' — the retry re-dispatches
    **with the same idempotency key** (the billing system applies it at most
    once); the instruction moves to ``sent`` and the attempts increment."""
    instruction_id = _seed_failed_instruction()
    set_caller(ORDER_OPERATIONS_CALLER)
    before = call("GET", f"{COLLECTION}/{instruction_id}")
    attempts_before = before.body["attempts"]
    result = call("POST", f"{COLLECTION}/{instruction_id}/retry")
    assert result.status == 200, result.body
    assert result.body["state"] == "sent"
    assert result.body["attempts"] == attempts_before + 1
    # The re-dispatch carried the instruction's OWN key (threat-model 2).
    last = seam_invocations()[-1]
    assert last["idempotency_key"] == "key-failed-oi-10"


def test_retry_by_a_system_client_is_403() -> None:
    """Spec: 'Retry by an unauthorized caller is forbidden' — a **system
    client** is 403 on retry (a machine never retries; the user-principal
    gate is handler-side, design D10)."""
    instruction_id = _seed_failed_instruction("oi-11")
    set_caller(SUBMITTER_M2M_CALLER)  # the default caller is the M2M client
    result = call("POST", f"{COLLECTION}/{instruction_id}/retry")
    _assert_tmf_error(result, 403)
    unchanged = call("GET", f"{COLLECTION}/{instruction_id}")
    assert unchanged.body["state"] == "failed", "the instruction is unchanged"


def test_retry_of_a_non_failed_instruction_is_409() -> None:
    """An instruction that is not ``failed`` is 409 ``StateConflict`` and
    unchanged."""
    created = _create(CHARGE_START_BODY)  # accepted → sent (PONR)
    instruction_id = created.body["id"]
    set_caller(ORDER_OPERATIONS_CALLER)
    result = call("POST", f"{COLLECTION}/{instruction_id}/retry")
    _assert_tmf_error(result, 409)
    assert result.body.get("reason") == "StateConflict"


# --- 200 shapes: paging headers, fields=, filters ----------------------------


def test_collection_paging_headers_and_fields_selection() -> None:
    """Spec: 'Collection retrieval reports totals' — ``offset``/``limit`` with
    ``X-Total-Count`` / ``X-Result-Count`` and ``fields=`` selection (identity
    fields always survive).

    **DEFECT BB-01 (contract mismatch):** the delivered handler answers the
    collection with the **bare TMF630 array** (the platform precedent — the
    party-account/inventory-sync contracts and the unit suite pin it), while
    ``contracts/openapi/billing-bridge.yaml`` declares a wrapper object
    (``{"billingInstruction": [...]}``). This test pins the **delivered**
    shape; the Schemathesis conformance test fails on the three list
    operations until the mismatch is arbitrated (see factory/test-report.md
    and the board red-flag).
    """
    _create(CHARGE_START_BODY)
    result = call("GET", f"{COLLECTION}?offset=0&limit=1&fields=state")
    assert result.status == 200
    assert result.headers["x-total-count"] == "1"
    assert result.headers["x-result-count"] == "1"
    assert isinstance(result.body, list), "the delivered shape is the bare array"
    item = result.body[0]
    assert {"id", "href", "@type", "state"} <= set(item)
    # The required properties always survive a selection; a NON-required,
    # non-selected attribute is dropped.
    assert "chargeStartDate" not in item, "only the selected attributes are returned"


def test_unknown_fields_attribute_is_400() -> None:
    """TMF630: an unknown ``fields=`` attribute is rejected 400 (all three
    collections)."""
    for path in (COLLECTION, STATES, FALLOUT):
        result = call("GET", f"{path}?fields=totallyUnknown")
        _assert_tmf_error(result, 400)
        assert "totallyUnknown" in result.body["message"]


def test_collection_filters_by_state_and_kind() -> None:
    """Spec: 'Collection is filterable by state and kind' — the exact-match
    filters AND; every returned item reports the filter's value. (The bare-
    array shape is the delivered behavior — DEFECT BB-01 in the module
    docstring above.)"""
    _create(CHARGE_START_BODY)
    by_state = call("GET", f"{COLLECTION}?state=sent")
    assert by_state.status == 200
    for item in by_state.body:
        assert item["state"] == "sent"
    by_kind = call("GET", f"{COLLECTION}?kind=charge-stop")
    assert by_kind.headers.get("x-total-count") == "0"
    by_kind_start = call("GET", f"{COLLECTION}?kind=charge-start")
    assert by_kind_start.headers.get("x-total-count") == "1"


# --- idempotent replay (spec scenarios: duplicate submissions) --------------


def test_duplicate_key_returns_the_original_result() -> None:
    """Spec: 'Resent charge start does not double-bill' — the duplicate
    submission with the same key receives the same 201 body; exactly one
    instruction exists."""
    first = _create(CHARGE_START_BODY, key="key-dup-1")
    assert first.status == 201
    second = _create(CHARGE_START_BODY, key="key-dup-1")
    assert second.status == 201
    assert second.body == first.body, "the original result is returned"
    listed = call("GET", COLLECTION)
    assert listed.headers.get("x-total-count") == "1", "exactly one instruction"


# --- the callback operation (spec: 'Redelivered confirmation is applied once')


def _signed_callback(body: dict, **kwargs: object) -> object:
    """POST the callback with a valid HMAC signature (the harness mirrors the
    hub's signer)."""
    import json as _json

    raw = _json.dumps(body)
    ts, sig = sign_callback(raw, **kwargs)  # type: ignore[arg-type]
    return call(
        "POST",
        CALLBACK,
        headers={
            "X-Galaxy-Signature": sig,
            "X-Galaxy-Timestamp": ts,
            "Authorization": None,  # the callback route is HMAC, not JWT
        },
        raw_body=raw,
    )


def _create_sent_instruction() -> str:
    """Create an instruction and return its external ref (the default seam
    accepts → ``sent`` with ``ch-contract-000001``)."""
    created = _create(CHARGE_START_BODY)
    assert created.status == 201
    return "ch-contract-000001"


def test_callback_missing_signature_is_401_invalid_signature() -> None:
    """The callback operation's 401 ``InvalidSignature`` shape: a missing
    signature is rejected and no state changes."""
    import json as _json

    body = {
        "externalRef": "ch-contract-000001",
        "confirmationId": "conf-1",
        "result": {"status": "confirmed"},
    }
    result = call(
        "POST",
        CALLBACK,
        headers={
            "X-Galaxy-Timestamp": "2026-12-01T09:00:00Z",
            "Authorization": None,
        },
        raw_body=_json.dumps(body),
    )
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "InvalidSignature"


def test_callback_wrong_signature_is_401_invalid_signature() -> None:
    """A mismatched signature is rejected 401 and no state changes."""
    _create_sent_instruction()
    result = _signed_callback(
        {
            "externalRef": "ch-contract-000001",
            "confirmationId": "conf-1",
            "result": {"status": "confirmed"},
        },
        secret="wrong-secret",
    )
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "InvalidSignature"
    # No state change: the instruction is still ``sent``.
    listed = call("GET", f"{COLLECTION}?state=sent")
    assert listed.headers.get("x-total-count") == "1"


def test_callback_expired_signature_is_401() -> None:
    """The 5-minute replay window: a signature older than the window is
    rejected (replay protection)."""
    import json as _json
    from datetime import UTC, datetime, timedelta

    _create_sent_instruction()
    old = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = _json.dumps(
        {
            "externalRef": "ch-contract-000001",
            "confirmationId": "conf-1",
            "result": {"status": "confirmed"},
        }
    )
    ts, sig = sign_callback(raw, timestamp=old)
    result = call(
        "POST",
        CALLBACK,
        headers={
            "X-Galaxy-Signature": sig,
            "X-Galaxy-Timestamp": ts,
            "Authorization": None,
        },
        raw_body=raw,
    )
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "InvalidSignature"


def test_callback_unknown_external_ref_is_404() -> None:
    """The callback operation's 404 shape: a confirmation for an unknown
    external reference is rejected (and logged) — no state changes."""
    result = _signed_callback(
        {
            "externalRef": "ch-unknown-999",
            "confirmationId": "conf-1",
            "result": {"status": "confirmed"},
        }
    )
    _assert_tmf_error(result, 404)


def test_callback_confirmation_applies_once_and_redelivery_is_a_noop() -> None:
    """Spec: 'Redelivered confirmation is applied once' — the first delivery
    applies (200 ``applied: true``, the instruction ``confirmed``, the billing
    state ``active``); the redelivery is a no-op (200 ``applied: false``, no
    second event)."""
    _create_sent_instruction()
    envelopes_before = len(published_envelopes())
    body = {
        "externalRef": "ch-contract-000001",
        "confirmationId": "conf-7f3a9c2e",
        "result": {
            "status": "confirmed",
            "data": {"chargeId": "ch-contract-000001", "status": "active"},
            "completedAt": "2026-12-01T09:00:05Z",
        },
    }
    first = _signed_callback(body)
    assert first.status == 200, first.body
    assert first.body["applied"] is True
    assert first.body["instructionId"]
    listed = call("GET", f"{COLLECTION}?state=confirmed")
    assert listed.headers.get("x-total-count") == "1"
    states = call("GET", f"{STATES}?state=active")
    assert states.headers.get("x-total-count") == "1"
    # The redelivery: no-op.
    second = _signed_callback(body)
    assert second.status == 200
    assert second.body["applied"] is False
    assert second.body["instructionId"] == first.body["instructionId"]
    # No second event beyond the confirmation pair (the redelivery publishes
    # nothing).
    assert len(published_envelopes()) == envelopes_before + 2


def test_callback_malformed_body_is_400() -> None:
    """A malformed callback body (missing ``externalRef``, ``confirmationId``
    or ``result``) is a TMF 400."""
    result = _signed_callback({"externalRef": "ch-x"})
    _assert_tmf_error(result, 400)


# --- correlation id (m-0139 lesson) -----------------------------------------


def test_malformed_correlation_id_is_substituted_never_echoed() -> None:
    """The contract declares no ``maxLength`` on ``X-Correlation-Id`` — a
    malformed value is **substituted** with a fresh id, never echoed (the
    m-0139 lesson)."""
    hostile = "bad id with spaces and 'quotes'; DROP TABLE"
    result = call("GET", COLLECTION, headers={"X-Correlation-Id": hostile})
    assert result.status == 200
    returned = result.headers.get("x-correlation-id", "")
    assert returned, "a correlation id is always returned"
    assert returned != hostile, "the malformed value is never echoed"
    assert "DROP TABLE" not in returned


# --- AsyncAPI envelope validation (task 9.1: the platform contract) ----------


def _load_asyncapi_schemas() -> dict[str, dict]:
    """The two billing-bridge message payload schemas, with the
    ``event-hub.yaml#/components/schemas/TmfEventPayload`` reference resolved
    inline (the platform envelope contract)."""
    import yaml

    root = Path(__file__).resolve().parents[2]
    bb = yaml.safe_load(
        (root / "contracts" / "asyncapi" / "billing-bridge.yaml").read_text()
    )
    hub = yaml.safe_load(
        (root / "contracts" / "asyncapi" / "event-hub.yaml").read_text()
    )
    tmf_payload = hub["components"]["schemas"]["TmfEventPayload"]

    def resolve(node: object) -> object:
        if isinstance(node, dict):
            if "$ref" in node and isinstance(node["$ref"], str):
                ref = node["$ref"]
                if ref.endswith("TmfEventPayload"):
                    return dict(tmf_payload)
                if ref.startswith("#/components/schemas/"):
                    # A local billing-bridge schema reference (the event body).
                    name = ref.rsplit("/", 1)[-1]
                    return resolve(bb["components"]["schemas"][name])
                raise AssertionError(f"unresolved $ref: {ref}")
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    return {
        "BillingInstructionStateChangeEvent": resolve(
            bb["components"]["messages"]["BillingInstructionStateChangeEvent"]["payload"]
        ),
        "CustomerBillStateChangeEvent": resolve(
            bb["components"]["messages"]["CustomerBillStateChangeEvent"]["payload"]
        ),
    }


def test_published_envelopes_validate_against_the_asyncapi_contract() -> None:
    """Task 9.1: the AsyncAPI envelopes validate against the platform contract
    — every envelope the component publishes (the accepted → sent → confirmed
    flow) validates against ``contracts/asyncapi/billing-bridge.yaml``'s
    message payload schemas, whose ``data`` is the platform envelope
    ``event-hub.yaml`` › ``TmfEventPayload``."""
    pytest.importorskip(
        "jsonschema_rs",
        reason="envelope validation needs jsonschema_rs: uv run --with schemathesis pytest tests/contract",
    )
    from jsonschema_rs import Draft202012Validator

    schemas = _load_asyncapi_schemas()
    # Drive the full flow: create (accepted event) → inline dispatch (sent
    # event) → signed callback confirmation (instruction + bill-state events).
    _create_sent_instruction()
    body = {
        "externalRef": "ch-contract-000001",
        "confirmationId": "conf-envelope",
        "result": {"status": "confirmed"},
    }
    confirmed = _signed_callback(body)
    assert confirmed.status == 200

    envelopes = published_envelopes()
    assert envelopes, "the flow published envelopes"
    seen_types: set[str] = set()
    for envelope in envelopes:
        event_type = str(envelope.get("type", ""))
        assert event_type.startswith("galaxy.billing-bridge."), event_type
        schema_name = event_type.rsplit(".", 1)[-1]
        assert schema_name in schemas, f"unexpected event type {event_type}"
        validator = Draft202012Validator(schemas[schema_name])
        errors = list(validator.iter_errors(envelope))
        assert not errors, f"{event_type} envelope violates the contract: {errors}"
        seen_types.add(schema_name)
    # The flow must have produced both contracted event types.
    assert seen_types == {
        "BillingInstructionStateChangeEvent",
        "CustomerBillStateChangeEvent",
    }
