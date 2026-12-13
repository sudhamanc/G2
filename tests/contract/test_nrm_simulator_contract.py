"""Contract test: the NRM-simulator API vs contracts/openapi/simulators/nrm.yaml.

Task 9.1 of add-nrm-simulator-and-billing-bridge. Schemathesis drives the real
``nrm_simulator.router.handler`` (via the WSGI adapter in
``nrm_simulator_wsgi.py``) with generated requests and validates every response
against the OpenAPI contract: status-code conformance, content type, the
vendor-style ``VendorError`` bodies on the data API, the TMF ``Error`` bodies
on the control API, the ``SimBillingAccount`` / ``Charge`` / ``ChargeRecord`` /
``SimulatorConfig`` resource schemas and the paging headers.

The harness runs a **healthy admin** configuration (see
``nrm_simulator_wsgi.py``): a verified admin caller is injected in place of JWT
verification and the run-state store is the real store over a moto-backed
DynamoDB. The paths that are therefore **unreachable in this harness** — and
covered by the unit and security suites instead — are:

- **401** (tampered / expired / wrong-audience tokens): the harness answers a
  *missing* bearer token with the TMF 401 ``MissingToken`` (the deployed
  behaviour, exercised here and in the explicit shape test below), but the
  token's content is not verified. ``packages/py-common/tests/test_auth.py``
  and ``simulators/nrm/tests/test_api.py`` cover the rest;
- **the data API's 2xx paths**: generated traffic deliberately does NOT carry
  the harness's fake ``X-Api-Key`` (the 401 path is what generated cases
  exercise); the 2xx paths are pinned by the explicit shape tests below and
  the unit suites;
- **real HTTP callbacks**: the signed-callback sender is a recorder.

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: the data API's 401 (missing/wrong key) and
vendor-style error shapes, the charge lifecycle (start → duplicate-key →
duplicate-order-item → stop → already-stopped), the five scripted scenarios
(``down`` / ``reject-charge-start`` / ``late-confirmation`` / live scenario
switch), the invalid-configuration legs (previous config kept), the closed
config payload, the control API's 401/403 gates, the charge history, the reset
and the deterministic replay. Each maps to a spec-delta scenario or a
threat-model mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_nrm_simulator_contract.py -q

After the dev deployment (task 10.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/simulators/nrm.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-NrmSimulator"]["ApiEndpoint"])')" \
        --checks all --header "X-Api-Key=$NRM_API_KEY"
"""

from __future__ import annotations

from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

import nrm_simulator_wsgi as harness
from hypothesis import settings as _hypothesis_settings
from nrm_simulator_wsgi import (
    STATE_TABLE,
    app,
    call,
    callback_sends,
    reset_harness,
    set_caller,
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
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

#: The data API's paths (API-key auth; generated traffic deliberately does NOT
#: carry the key — the 401 path is what generated cases exercise).
_DATA_PATHS = frozenset(
    {
        "/v1/billingAccounts",
        "/v1/billingAccounts/{id}",
        "/v1/charges",
        "/v1/charges/{id}",
        "/v1/charge-stops",
    }
)

#: The control API's config path (the SSRF-guarded ``callbackUrl``).
CONFIG = "/_sim/nrm/config"

#: A valid charge-start body (the contract's example shape).
CHARGE_START_BODY: dict[str, Any] = {
    "billingAccountId": "ba-77",
    "orderItemRef": "oi-9",
    "chargeStartDate": "2026-12-01",
    "chargeType": "recurring",
}


@pytest.fixture(scope="module", autouse=True)
def _moto_state_table() -> Any:
    """A moto-backed DynamoDB run-state table for the whole module (the
    simulator's single table: config, accounts, charges, the order-item index,
    charge records and idempotency records)."""
    import boto3
    from moto import mock_aws

    with harness.caller_injection(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=STATE_TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded run state before every test."""
    reset_harness()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the NRM-simulator caller injection for this test.

    The m-0200 lesson: every contract harness replaces
    ``galaxy_common.handler.authenticate`` with its own fake, and the
    **last-imported** harness wins process-wide. In a combined
    ``pytest tests/contract`` run another component's harness may be imported
    after this one, so without re-applying the NRM injection the control-API
    tests would run under another component's injected principal (the admin
    gate would see the wrong caller). This fixture re-applies the NRM
    injection for the wrapped test and restores the previous one afterwards.
    """
    with harness.caller_injection():
        yield


# The harness serves the contract at /openapi.json (see nrm_simulator_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(nrm_simulator=schema)
def test_nrm_simulator_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the
    vendor-style ``VendorError`` bodies on the data API, the TMF ``Error``
    bodies on the control API, and the resource schemas on success responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods (asserted in ``simulators/nrm/tests/test_api.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified admin
    caller and deliberately does not verify the token's content (JWT
    verification is proven in ``packages/py-common/tests/test_auth.py`` and
    the simulator's unit suites); a *missing* bearer token is still answered
    with the TMF 401 ``MissingToken`` (the deployed behaviour), so the
    negative-auth path is exercised — only the "accepts a garbage token"
    heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for the **data endpoints**
    and ``putSimConfig``: (1) the data endpoints require the registry entry's
    ``X-Api-Key`` — generated traffic deliberately does NOT carry the harness's
    fake key (the 401 path is what generated cases exercise; the 2xx paths are
    pinned by the explicit shape tests below and the unit suites), and the
    charge start additionally requires a seeded billing account the schema does
    not force; (2) ``putSimConfig``'s ``callbackUrl`` is validated by the SSRF
    guard (TM-IS-03) — a schema-valid but unsafe URL (private range,
    unresolvable host) is a correct 400 with the previous config kept, a
    security control the generator cannot satisfy. The guard's ranges are
    pinned by ``test_url_guard.py`` and the security suite.

    ``negative_data_rejection`` (ST201) is **active** — **TEST-NRM-1** (minor,
    owner backend-developer, fixed 157453b) is resolved: the list filter
    parameters (``listSimCharges``' ``orderItemRef``/``billingAccountId``/
    ``status`` and ``listSimChargeRecords``' ``kind``/``status``/
    ``orderItemRef``) are now validated like the paging parameters — a
    schema-violating filter value answers a vendor 400 naming the parameter
    instead of a misleading 200 empty page.

    ``response_schema_conformance`` (ST108) is **active** — the two findings
    that once forced its exclusion are fixed:

    - **TEST-NRM-2** (minor, fixed 027f449): a malformed (non-object) JSON
      body on a data command answered a **TMF-shaped** 400 before the handler
      ran, violating the contract's declared **vendor-style** ``VendorError``
      400. The data surface now answers **every** 400 as the vendor shape
      (``_vendor_400`` wraps the six data cores; a body pre-check answers the
      malformed-body case before the shared parse).
    - **TEST-NRM-3** (minor, fixed 539d581): the contract's ``SimulatorConfig``
      declared ``callbackUrl`` as a required string, but the seeded default has
      **no** callbackUrl (``null``). The contract now declares it optional and
      ``[string, "null"]`` (``null`` clears it); the delivered shape matches.
    """
    path = case.operation.path
    excluded = [unsupported_method, ignored_auth]
    if path in _DATA_PATHS or (path == CONFIG and case.method == "PUT"):
        excluded.append(positive_data_acceptance)
    case.call_and_validate(excluded_checks=excluded)


# ===========================================================================
# Explicit shape tests — the deterministic pins the generated cases cannot
# guarantee (each maps to a spec scenario or threat-model mitigation).
# ===========================================================================


def _assert_vendor_error(result: tuple[int, dict[str, str], Any], status: int) -> None:
    """The vendor-style error shape: ``{error: {code, reason}}`` with a
    non-empty reason."""
    actual_status, _headers, body = result
    assert actual_status == status, f"expected {status}, got {actual_status}: {body}"
    assert isinstance(body, dict) and "error" in body, body
    assert body["error"].get("code"), "VendorError.code must be non-empty"
    assert body["error"].get("reason"), "VendorError.reason must be non-empty"


def _assert_tmf_error(result: tuple[int, dict[str, str], Any], status: int) -> None:
    """The TMF error shape (the control API): non-empty ``code``/``reason``."""
    actual_status, _headers, body = result
    assert actual_status == status, f"expected {status}, got {actual_status}: {body}"
    assert isinstance(body, dict)
    assert body.get("code"), "TMF Error.code must be non-empty"
    assert body.get("reason"), "TMF Error.reason must be non-empty"


# --- data API auth (spec: 'Unauthenticated caller is rejected') --------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/billingAccounts"),
        ("GET", "/v1/billingAccounts/ba-77"),
        ("POST", "/v1/charges"),
        ("GET", "/v1/charges"),
        ("GET", "/v1/charges/ch-000000000000"),
        ("POST", "/v1/charge-stops"),
    ],
)
def test_data_api_missing_key_is_vendor_401(method: str, path: str) -> None:
    """Spec: 'Unauthenticated caller is rejected' — a missing ``X-Api-Key`` is
    the vendor-style 401 (the data API's auth)."""
    result = call(method, path, api_key=None, json_body=CHARGE_START_BODY)
    _assert_vendor_error(result, 401)
    assert result[2]["error"]["code"] == "UNAUTHORIZED"


def test_data_api_wrong_key_is_vendor_401_no_state_change() -> None:
    """A wrong ``X-Api-Key`` is the vendor-style 401 and nothing is applied
    (TM-IS-05; the constant-time comparison is the security suite's job)."""
    result = call(
        "POST",
        "/v1/charges",
        api_key="wrong-key",
        headers={"Idempotency-Key": "key-wrong-1"},
        json_body=CHARGE_START_BODY,
    )
    _assert_vendor_error(result, 401)
    listed = call("GET", "/v1/charges?orderItemRef=oi-9")
    assert listed[2]["charges"] == [], "no charge is created"


# --- charge lifecycle (spec scenarios) --------------------------------------


def test_seeded_account_accepts_a_charge_start() -> None:
    """Spec: 'Seeded billing account accepts a charge start' — a charge start
    against a seeded account is accepted (201, status ``pending`` — the
    acceptance snapshot; the confirmation follows via the callback)."""
    status, _headers, body = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-start-1"},
        json_body=CHARGE_START_BODY,
    )
    assert status == 201, body
    assert body["chargeId"].startswith("ch-")
    assert body["status"] == "pending"
    assert body["billingAccountId"] == "ba-77"
    assert body["orderItemRef"] == "oi-9"
    # The stored charge is activated (the poll status read resolves it).
    fetched = call("GET", f"/v1/charges/{body['chargeId']}")
    assert fetched[0] == 200
    assert fetched[2]["status"] == "active"


def test_duplicate_charge_start_does_not_double_bill() -> None:
    """Spec: 'Duplicate charge start does not double-bill' — a duplicate start
    with the same key returns the **original** charge and holds exactly one
    charge for the order item."""
    first = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-dup-1"},
        json_body=CHARGE_START_BODY,
    )
    assert first[0] == 201
    second = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-dup-1"},
        json_body=CHARGE_START_BODY,
    )
    assert second[0] == 201
    assert second[2] == first[2], "the original result is returned"
    listed = call("GET", "/v1/charges?orderItemRef=oi-9")
    assert listed[2]["charges"][0]["chargeId"] == first[2]["chargeId"]
    assert listed[1]["x-total-count"] == "1", "exactly one charge"


def test_duplicate_start_different_key_returns_the_existing_charge() -> None:
    """The order-item index guard: a duplicate start for the same
    ``orderItemRef`` under a *different* key returns the existing charge —
    exactly one active charge per order item (the spec's scenario)."""
    first = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-a"},
        json_body=CHARGE_START_BODY,
    )
    second = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-b"},
        json_body=CHARGE_START_BODY,
    )
    assert second[0] == 201
    assert second[2]["chargeId"] == first[2]["chargeId"]
    listed = call("GET", "/v1/charges?orderItemRef=oi-9")
    assert listed[1]["x-total-count"] == "1", "exactly one charge"


def test_charge_stop_terminates_the_charge() -> None:
    """Spec: 'Charge stop terminates the charge' — the stop moves the charge to
    ``stopped`` (``stoppedAt`` set); the response **is** the confirmation
    (sync completion)."""
    started = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-stop-start"},
        json_body=CHARGE_START_BODY,
    )
    charge_id = started[2]["chargeId"]
    stopped = call(
        "POST",
        "/v1/charge-stops",
        headers={"Idempotency-Key": "key-stop-1"},
        json_body={"chargeId": charge_id},
    )
    assert stopped[0] == 200, stopped[2]
    assert stopped[2]["status"] == "stopped"
    assert stopped[2]["stoppedAt"], "the stop timestamp is set"
    fetched = call("GET", f"/v1/charges/{charge_id}")
    assert fetched[2]["status"] == "stopped"


def test_charge_stop_unknown_charge_is_vendor_404() -> None:
    """Stopping an unknown charge is a vendor-style 404."""
    result = call(
        "POST",
        "/v1/charge-stops",
        headers={"Idempotency-Key": "key-stop-404"},
        json_body={"chargeId": "ch-000000000000"},
    )
    _assert_vendor_error(result, 404)
    assert result[2]["error"]["code"] == "NOT_FOUND"


def test_charge_stop_already_stopped_is_vendor_409() -> None:
    """Stopping an already-stopped charge is a vendor-style 409 (no state
    change)."""
    started = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-stop-start-2"},
        json_body=CHARGE_START_BODY,
    )
    charge_id = started[2]["chargeId"]
    call(
        "POST",
        "/v1/charge-stops",
        headers={"Idempotency-Key": "key-stop-first"},
        json_body={"chargeId": charge_id},
    )
    again = call(
        "POST",
        "/v1/charge-stops",
        headers={"Idempotency-Key": "key-stop-again"},
        json_body={"chargeId": charge_id},
    )
    _assert_vendor_error(again, 409)
    assert again[2]["error"]["code"] == "CHARGE_ALREADY_STOPPED"


def test_charge_start_missing_field_is_vendor_400() -> None:
    """A missing ``billingAccountId``/``orderItemRef``/``chargeStartDate`` on a
    charge start is a vendor-style 400 (non-empty reason)."""
    for missing in ("billingAccountId", "orderItemRef", "chargeStartDate"):
        body = {k: v for k, v in CHARGE_START_BODY.items() if k != missing}
        result = call(
            "POST",
            "/v1/charges",
            headers={"Idempotency-Key": f"key-missing-{missing}"},
            json_body=body,
        )
        _assert_vendor_error(result, 400)


def test_charge_start_without_idempotency_key_is_vendor_400() -> None:
    """The charge command requires an ``Idempotency-Key`` (AGENTS.md §8.2)."""
    result = call("POST", "/v1/charges", json_body=CHARGE_START_BODY)
    _assert_vendor_error(result, 400)


def test_data_get_routes_answer_schema_violating_input_as_vendor_400() -> None:
    """TEST-NRM-2 (027f449): the data GET routes are wrapped in ``_vendor_400``,
    so a schema-violating query (non-integer paging, an out-of-enum or
    minLength-1-violating filter) answers the **vendor** 400 shape — not the TMF
    shape and never a silent 200. (m-0810 verification.)"""
    # GET /v1/billingAccounts: non-integer paging is a vendor 400.
    _assert_vendor_error(call("GET", "/v1/billingAccounts?offset=abc"), 400)
    _assert_vendor_error(call("GET", "/v1/billingAccounts?limit=0"), 400)
    _assert_vendor_error(call("GET", "/v1/billingAccounts?limit=1001"), 400)
    # GET /v1/charges: an out-of-enum status and an empty minLength-1 filter are
    # vendor 400s (the contract's ChargeStatus enum / minLength-1 constraints).
    _assert_vendor_error(call("GET", "/v1/charges?status=bogus"), 400)
    _assert_vendor_error(call("GET", "/v1/charges?orderItemRef="), 400)
    _assert_vendor_error(call("GET", "/v1/charges?billingAccountId="), 400)


def test_unknown_billing_account_is_vendor_409() -> None:
    """A charge start against an unknown billing account is a vendor-style
    409 (no charge created)."""
    result = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-unknown-account"},
        json_body={**CHARGE_START_BODY, "billingAccountId": "ba-999"},
    )
    _assert_vendor_error(result, 409)
    assert result[2]["error"]["code"] == "CHARGE_START_REJECTED"


# --- billing accounts (spec: 'Collection retrieval reports totals') ----------


def test_billing_accounts_list_and_get() -> None:
    """Spec: 'Collection retrieval reports totals' — the seeded accounts are
    listed with the totals headers and retrievable by id."""
    listed = call("GET", "/v1/billingAccounts")
    assert listed[0] == 200
    assert listed[1]["x-total-count"] == "2"
    assert {a["id"] for a in listed[2]["billingAccounts"]} == {"ba-77", "ba-88"}
    fetched = call("GET", "/v1/billingAccounts/ba-77")
    assert fetched[0] == 200
    assert fetched[2]["id"] == "ba-77"
    assert fetched[2]["currency"] == "USD"


def test_unknown_billing_account_is_vendor_404() -> None:
    result = call("GET", "/v1/billingAccounts/ba-999")
    _assert_vendor_error(result, 404)


def test_charge_listing_filters_and_paging() -> None:
    """The charge listing's filters (``orderItemRef``, ``billingAccountId``,
    ``status``) and ``offset``/``limit`` paging with the totals headers."""
    for index in range(3):
        call(
            "POST",
            "/v1/charges",
            headers={"Idempotency-Key": f"key-list-{index}"},
            json_body={**CHARGE_START_BODY, "orderItemRef": f"oi-{index}"},
        )
    by_item = call("GET", "/v1/charges?orderItemRef=oi-1")
    assert by_item[1]["x-total-count"] == "1"
    by_account = call("GET", "/v1/charges?billingAccountId=ba-77")
    assert by_account[1]["x-total-count"] == "3"
    paged = call("GET", "/v1/charges?offset=0&limit=2")
    assert paged[1]["x-total-count"] == "3"
    assert paged[1]["x-result-count"] == "2"
    assert len(paged[2]["charges"]) == 2


# --- scripted scenarios (spec scenarios) ------------------------------------


def _set_scenario(scenario: str) -> None:
    status, _headers, body = call("PUT", CONFIG, json_body={"scenario": scenario})
    assert status == 200, body


def test_down_scenario_makes_billing_calls_fail() -> None:
    """Spec: 'Down scenario makes billing calls fail' — under ``down`` a charge
    start or stop is rejected with a vendor-style error and no charge state
    changes (the spec scenario's legs)."""
    _set_scenario("down")
    result = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-down-1"},
        json_body=CHARGE_START_BODY,
    )
    _assert_vendor_error(result, 503)
    assert result[2]["error"]["code"] == "NRM_UNAVAILABLE"
    stopped = call(
        "POST",
        "/v1/charge-stops",
        headers={"Idempotency-Key": "key-down-stop"},
        json_body={"chargeId": "ch-000000000000"},
    )
    _assert_vendor_error(stopped, 503)
    # No state changes: no charge was created.
    _set_scenario("happy")
    listed = call("GET", "/v1/charges")
    assert listed[2]["charges"] == []


def test_reject_scenario_produces_fallout_inducing_rejections() -> None:
    """Spec: 'Reject scenario produces fallout-inducing rejections' — under
    ``reject-charge-start`` every charge start is rejected with a vendor-style
    error (non-empty reason) and no charge is created."""
    _set_scenario("reject-charge-start")
    result = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-reject-1"},
        json_body=CHARGE_START_BODY,
    )
    _assert_vendor_error(result, 409)
    assert result[2]["error"]["code"] == "CHARGE_START_REJECTED"
    assert result[2]["error"]["reason"]
    _set_scenario("happy")
    listed = call("GET", "/v1/charges?orderItemRef=oi-9")
    assert listed[2]["charges"] == [], "no charge is created"


def test_late_confirmation_scenario_delivers_the_callback() -> None:
    """Spec: 'Late-confirmation scenario delays the confirmation' — the charge
    is accepted (201) and the confirmation is delivered via the signed
    callback (the recorder stands in for the hub's receiver; the delay beyond
    the platform's timeout is the integration suite's leg). The callback body
    is the vendor charge resource (D5a item 3 — chargeId at the payload root,
    the hub receiver's externalRefPath).

    ``callbackDelayMs`` is set to 0 in the same request as the scenario switch
    so the suite does not sleep the scenario's 300 s confirmation delay (the
    delay itself is the integration suite's leg)."""
    call(
        "PUT",
        CONFIG,
        json_body={
            "callbackUrl": "https://hub.example.com/callback",
            "scenario": "late-confirmation",
            "callbackDelayMs": 0,
        },
    )
    result = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-late-1"},
        json_body=CHARGE_START_BODY,
    )
    assert result[0] == 201, result[2]
    # The poll status read resolves the charge (the polling fallback).
    fetched = call("GET", f"/v1/charges/{result[2]['chargeId']}")
    assert fetched[2]["status"] == "active"
    # The signed callback was queued for delivery (the recorder).
    sends = callback_sends()
    assert len(sends) == 1
    assert sends[0]["callback_url"] == "https://hub.example.com/callback"
    # D5a item 3 (BB-DEV-3, commit a381736): the callback body is the **vendor
    # charge resource** — chargeId at the payload ROOT (the hub receiver
    # evaluates the operation's externalRefPath $.chargeId against the payload
    # root), status "active", activatedAt set, closed per the contract's Charge
    # schema. The hub->caller delivery envelope ({externalRef, confirmationId,
    # result}) is the hub's own delivery shape and is NEVER sent by a vendor.
    payload = sends[0]["payload"]
    assert payload["chargeId"] == result[2]["chargeId"]
    assert payload["status"] == "active"
    assert payload["activatedAt"]
    assert "externalRef" not in payload
    assert "result" not in payload


def test_live_scenario_switch_during_a_run() -> None:
    """Spec: 'Live scenario switch during a run' — the scenario is switched
    mid-run through the control API and takes effect for subsequent calls,
    without redeploying the platform or the simulator."""
    _set_scenario("happy")
    first = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-switch-1"},
        json_body=CHARGE_START_BODY,
    )
    assert first[0] == 201
    _set_scenario("reject-charge-start")
    second = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-switch-2"},
        json_body={**CHARGE_START_BODY, "orderItemRef": "oi-99"},
    )
    assert second[0] == 409
    _set_scenario("happy")
    third = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-switch-3"},
        json_body={**CHARGE_START_BODY, "orderItemRef": "oi-100"},
    )
    assert third[0] == 201


# --- configuration (spec: 'Invalid configuration is rejected') ---------------


@pytest.mark.parametrize(
    "update,fragment",
    [
        ({"failureRate": 150}, "failureRate"),
        ({"failureRate": -1}, "failureRate"),
        ({"latencyMs": -5}, "latencyMs"),
        ({"callbackDelayMs": -5}, "callbackDelayMs"),
        ({"scenario": "telepathy"}, "scenario"),
        ({"callbackUrl": "https://169.254.169.254/latest"}, "callbackUrl"),
        ({"callbackUrl": "http://hub.example.com/callback"}, "callbackUrl"),
    ],
)
def test_invalid_configuration_is_400_previous_config_kept(
    update: dict[str, Any], fragment: str
) -> None:
    """Spec: 'Invalid configuration is rejected' — an invalid configuration is
    rejected with a TMF-shaped 400 and the **previous configuration remains in
    effect**."""
    status, _headers, body = call("PUT", CONFIG, json_body=update)
    _assert_tmf_error((status, {}, body), 400)
    assert fragment in str(body.get("message", "")), body
    # The previous config is still in effect.
    current = call("GET", CONFIG)
    assert current[0] == 200
    if "scenario" in update:
        assert current[2]["scenario"] == "happy"
    if "latencyMs" in update:
        assert current[2]["latencyMs"] == 0  # the harness's seeded baseline


def test_closed_config_payload_unknown_key_is_400() -> None:
    """Threat-model 7: the config update payload is closed
    (``additionalProperties: false``) — an unknown key is rejected 400 naming
    the key, and the previous config remains in effect."""
    status, _headers, body = call(
        "PUT", CONFIG, json_body={"scenario": "down", "chargeCounter": 99}
    )
    _assert_tmf_error((status, {}, body), 400)
    assert "chargeCounter" in str(body.get("message", ""))
    current = call("GET", CONFIG)
    assert current[2]["scenario"] == "happy", "the previous config remains"


def test_config_update_takes_effect() -> None:
    """A valid config update replaces the configuration (the response is the
    new config; the change takes effect for subsequent calls)."""
    status, _headers, body = call(
        "PUT", CONFIG, json_body={"latencyMs": 42, "seed": "custom-seed"}
    )
    assert status == 200
    assert body["latencyMs"] == 42
    assert body["seed"] == "custom-seed"
    assert body["scenario"] == "happy"


def test_scenario_catalogue_lists_the_five_scenarios() -> None:
    """The scenario catalogue lists the five scripted scenarios with their
    behavior summaries."""
    status, _headers, body = call("GET", "/_sim/nrm/scenarios")
    assert status == 200
    names = {entry["name"] for entry in body["scenarios"]}
    assert names == {"happy", "slow", "reject-charge-start", "late-confirmation", "down"}
    for entry in body["scenarios"]:
        assert entry["description"]


# --- control API auth (spec scenarios) --------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", CONFIG),
        ("PUT", CONFIG),
        ("GET", "/_sim/nrm/scenarios"),
        ("POST", "/_sim/nrm/seed"),
        ("POST", "/_sim/nrm/reset"),
        ("GET", "/_sim/nrm/chargeRecords"),
        ("GET", "/_sim/nrm/chargeRecords/ch-000000000000"),
    ],
)
def test_control_api_missing_token_is_tmf_401(method: str, path: str) -> None:
    """Spec: 'Unauthenticated caller is rejected' — a missing token on the
    control API is the TMF-shaped 401; no state changes."""
    result = call(method, path, headers={"Authorization": None})
    _assert_tmf_error(result, 401)
    assert result[2].get("reason") == "MissingToken"


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", CONFIG),
        ("PUT", CONFIG),
        ("GET", "/_sim/nrm/scenarios"),
        ("POST", "/_sim/nrm/seed"),
        ("POST", "/_sim/nrm/reset"),
        ("GET", "/_sim/nrm/chargeRecords"),
    ],
)
def test_control_api_non_admin_is_tmf_403(method: str, path: str) -> None:
    """Spec: 'Caller without the admin role is forbidden' — an authenticated
    caller without the ``admin`` role is the TMF-shaped 403; no state changes."""
    from nrm_simulator_wsgi import ORDER_OPERATIONS_CALLER

    set_caller(ORDER_OPERATIONS_CALLER)
    result = call(method, path, json_body={"scenario": "down"} if method == "PUT" else None)
    _assert_tmf_error(result, 403)
    # No state change: the scenario is still happy.
    set_caller(harness.ADMIN_CALLER)
    current = call("GET", CONFIG)
    assert current[2]["scenario"] == "happy"


def test_admin_is_authorized() -> None:
    """Spec: 'Admin is authorized' — the admin caller reads and writes the
    control API."""
    config = call("GET", CONFIG)
    assert config[0] == 200
    scenarios = call("GET", "/_sim/nrm/scenarios")
    assert scenarios[0] == 200
    seeded = call("POST", "/_sim/nrm/seed")
    assert seeded[0] == 200
    assert seeded[2]["seeded"] is True
    assert seeded[2]["billingAccounts"] == 2


# --- charge history (spec: 'Charge record is retrievable by id') -------------


def test_charge_record_is_retrievable_by_id() -> None:
    """Spec: 'Charge record is retrievable by id' — the processed charge start
    is recorded (id, order-item reference, account reference, kind, status,
    idempotency key, timestamps) and retrievable by id and as a collection."""
    started = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-record-1"},
        json_body=CHARGE_START_BODY,
    )
    charge_id = started[2]["chargeId"]
    listed = call("GET", "/_sim/nrm/chargeRecords")
    assert listed[0] == 200
    assert listed[1]["x-total-count"] == "1"
    record = listed[2]["chargeRecords"][0]
    assert record["id"] == charge_id
    assert record["kind"] == "charge-start"
    assert record["orderItemRef"] == "oi-9"
    assert record["billingAccountRef"] == "ba-77"
    assert record["idempotencyKey"] == "key-record-1"
    assert record["createdAt"] and record["updatedAt"]
    fetched = call("GET", f"/_sim/nrm/chargeRecords/{charge_id}")
    assert fetched[0] == 200
    assert fetched[2]["id"] == charge_id


def test_charge_record_filters() -> None:
    """The charge history's filters (``kind``, ``status``, ``orderItemRef``)."""
    call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-filter-1"},
        json_body=CHARGE_START_BODY,
    )
    by_kind = call("GET", "/_sim/nrm/chargeRecords?kind=charge-start")
    assert by_kind[1]["x-total-count"] == "1"
    by_item = call("GET", "/_sim/nrm/chargeRecords?orderItemRef=oi-9")
    assert by_item[1]["x-total-count"] == "1"
    by_status = call("GET", "/_sim/nrm/chargeRecords?status=active")
    assert by_status[1]["x-total-count"] == "1"


def test_unknown_charge_record_is_tmf_404() -> None:
    result = call("GET", "/_sim/nrm/chargeRecords/ch-000000000000")
    _assert_tmf_error(result, 404)


# --- reset + deterministic replay (spec scenarios) --------------------------


def test_reset_clears_the_history() -> None:
    """Spec: 'Reset clears the history' — the reset clears the charge history
    and restores the seeded state; the collection read returns an empty result
    with ``X-Total-Count`` 0."""
    call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-reset-1"},
        json_body=CHARGE_START_BODY,
    )
    reset = call("POST", "/_sim/nrm/reset")
    assert reset[0] == 200
    assert reset[2]["reset"] is True
    assert reset[2]["clearedRecords"] >= 1
    listed = call("GET", "/_sim/nrm/chargeRecords")
    assert listed[1]["x-total-count"] == "0"
    # The seeded state is restored (the accounts are back).
    accounts = call("GET", "/v1/billingAccounts")
    assert accounts[1]["x-total-count"] == "2"


def test_seeded_replay_is_deterministic() -> None:
    """Spec: 'Seeded replay is deterministic' — the same seed produces the same
    outcome pattern on replay: the deterministic charge id is identical after a
    reset for the same ``(seed, orderItemRef, kind)``."""
    first = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-replay-1"},
        json_body=CHARGE_START_BODY,
    )
    call("POST", "/_sim/nrm/reset")
    second = call(
        "POST",
        "/v1/charges",
        headers={"Idempotency-Key": "key-replay-2"},
        json_body=CHARGE_START_BODY,
    )
    assert first[2]["chargeId"] == second[2]["chargeId"], (
        "the deterministic charge id is identical on replay"
    )


def test_seed_is_idempotent() -> None:
    """``POST /_sim/nrm/seed`` is idempotent — re-seeding does not duplicate
    the accounts."""
    call("POST", "/_sim/nrm/seed")
    call("POST", "/_sim/nrm/seed")
    accounts = call("GET", "/v1/billingAccounts")
    assert accounts[1]["x-total-count"] == "2"
