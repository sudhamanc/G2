"""Contract test: the party-account API vs contracts/openapi/party-account.yaml.

Task 9.1 of add-party-account. Schemathesis drives the real
``party_account.router.handler`` (via the WSGI adapter in
``party_account_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``Customer`` / ``PartyRole`` / ``Account`` /
``PartyInteraction`` / ``SyncRun`` / ``PartyContextResolutionResult`` resource
schemas, the TMF630 conventions (``offset``/``limit`` paging with
``X-Total-Count`` / ``X-Result-Count``, ``fields=`` selection, the required
``Idempotency-Key`` on the three commands) and the closed command payloads
(``additionalProperties: false`` — T-9).

The harness runs a **healthy admin** configuration (see
``party_account_wsgi.py``): a verified admin caller is injected in place of
JWT verification and the policy client returns ``ALLOW`` by default. The
paths that are therefore **unreachable in this harness** — and covered by the
unit and security suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/party-account/tests/test_reads.py``
  (``test_unauthenticated_lookup_is_rejected_with_tmf_401``) covers the
  router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the **real-Cedar** verification of the
  deployed policy set (TM-PA-01 per-item gate + named-Client permit,
  TM-PA-02 row-filter) is ``tests/security/test_party_account_security.py``;
- **PM row-filtering**: the harness caller is an admin (no row-filter); the
  PM scoping legs are the security suite (fake-Cedar + real-Cedar) and the
  real-AWS integration suite (task 9.3).

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/503),
the closed command payloads (T-9 mass-assignment keys → 400 naming the key),
the required ``Idempotency-Key`` (``MissingIdempotencyKey``) and its replay,
the paging headers, ``fields=`` allow-lists, the resolution result shape and
the correlation-id substitution rule (m-0139). Each maps to a spec-delta
scenario or a threat-model mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_party_account_contract.py -q

After the dev deployment (task 11.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/party-account.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-PartyAccount"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from party_account_wsgi import (
    GROUP_PM_CALLER,
    IDEMPOTENCY_TABLE,
    PGM_CALLER,
    app,
    call,
    caller_injection,
    idempotency_table_env,
    remove_group_member,
    reset_harness,
    seed_group_coverage,
    seed_program_assignment,
    set_caller,
    set_policy,
    set_source,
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

CUSTOMERS = "/tmf-api/customerManagement/v5/customer"
PARTY_ROLES = "/tmf-api/partyManagement/v5/partyRole"
ACCOUNTS = "/tmf-api/accountManagement/v5/account"
EXTENSION = "/galaxy/party-account/v1"
RESOLVE_CONTEXT = f"{EXTENSION}/resolvePartyContext"
INTERACTIONS = f"{EXTENSION}/partyInteraction"
SYNC_RUNS = f"{EXTENSION}/syncRun"
REFERENCE = f"{EXTENSION}/reference"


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

    Every command (resolvePartyContext, createPartyInteraction,
    triggerSyncRun) carries the contract-required ``Idempotency-Key`` header,
    so the idempotency gateway persists its records here. The table name is
    module-private (``galaxy-idempotency-pa-contract``, the harness constant)
    and isolated from the other harnesses'; the env var is restored on
    teardown so the other contract modules keep their own configuration.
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
    """Fresh seeded DSQL + an empty idempotency table before every test.

    Each parametrized test is one operation; giving it a clean inventory and
    an empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _party_caller_injection() -> Iterator[None]:
    """Keep the party-account caller injection active for every test.

    Other contract harnesses (identity/product-ordering/project-management)
    replace ``galaxy_common.handler.authenticate`` process-wide at import; the
    last-imported harness wins, so a combined contract run would otherwise
    inject another component's caller and break the PM-scoping legs. The
    harness context manager re-applies the party-account fake and restores
    the previous one afterwards (m-0200 pattern).
    """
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


# The harness serves the contract at /openapi.json (see party_account_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(party_account=schema)
def test_party_account_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``Customer``, ``PartyRole``, ``Account``, ``PartyInteraction``,
    ``SyncRun``, ``PartyContextResolutionResult``) on success responses —
    including the paging headers (``X-Total-Count`` / ``X-Result-Count``) and
    the closed command payloads (``additionalProperties: false`` — T-9: a
    generated unknown key must be answered with a declared status, never
    silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/party-account/tests/test_reads.py``
    (``test_router_answers_unknown_route_with_tmf_404``)).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation
    (the product-catalog/product-ordering precedent): its premise — every
    schema-valid request is accepted — does not hold for this API.
    (1) The lookup operations take a generated ``{id}``/``{externalId}`` that
    references no seeded record, and the handler correctly answers a TMF 404
    naming the id (no reference is ever invented); (2) ``fields=`` is a
    free-form string whose allow-list the handler enforces (an unknown
    attribute is a correct 400); (3) the command payloads are closed and
    domain-validated — a schema-valid body can still carry a whitespace-only
    ``externalId``/``content`` (``minLength: 1`` admits it; the handler
    correctly rejects the empty-after-strip value) or an unknown interaction
    type. The referential and domain validation is covered by the explicit
    tests below and ``services/party-account/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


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


# --- 401: unauthenticated lookup / resolution is rejected (spec scenarios) --


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", CUSTOMERS),
        ("GET", f"{CUSTOMERS}/00000000-0000-4000-8000-000000000001"),
        ("GET", PARTY_ROLES),
        ("GET", ACCOUNTS),
        ("GET", f"{REFERENCE}/customer/customer-a"),
        ("POST", RESOLVE_CONTEXT),
        ("GET", INTERACTIONS),
        ("POST", INTERACTIONS),
        ("GET", SYNC_RUNS),
        ("POST", SYNC_RUNS),
    ],
)
def test_unauthenticated_request_is_rejected_with_tmf_401(
    method: str, path: str
) -> None:
    """Spec: 'Unauthenticated lookup is rejected' / 'Unauthenticated
    resolution is rejected' — 401 with a TMF-shaped body, no data returned."""
    result = call(method, path, headers={"Authorization": None})
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "MissingToken"


# --- 404: unknown reference is reported, not guessed (spec scenario) --------


def test_unknown_customer_id_is_404_naming_the_id() -> None:
    """Spec: 'Unknown reference is reported, not guessed' — the 404 names the
    id; no reference is invented."""
    result = call("GET", f"{CUSTOMERS}/99999999-0000-4000-8000-000000000099")
    _assert_tmf_error(result, 404)
    assert "99999999-0000-4000-8000-000000000099" in result.body["message"]


def test_unknown_external_id_is_404_naming_the_id() -> None:
    """Spec: 'Unknown reference is reported, not guessed' — the single-
    reference lookup 404s naming the external id."""
    result = call("GET", f"{REFERENCE}/account/ba-999")
    _assert_tmf_error(result, 404)
    assert "ba-999" in result.body["message"]


def test_unknown_sync_run_id_is_404_naming_the_id() -> None:
    result = call("GET", f"{SYNC_RUNS}/99999999-0000-4000-8000-000000000099")
    _assert_tmf_error(result, 404)
    assert "99999999-0000-4000-8000-000000000099" in result.body["message"]


# --- 400: closed command payloads (T-9 mass assignment) ---------------------


@pytest.mark.parametrize(
    "path,body",
    [
        (
            RESOLVE_CONTEXT,
            {"billingAccount": {"externalId": "ba-77"}, "injected": True},
        ),
        (RESOLVE_CONTEXT, {"relatedParty": [{"externalId": "x", "injected": 1}]}),
        (
            INTERACTIONS,
            {"partyExternalId": "p", "type": "query", "content": "c", "injected": True},
        ),
        (SYNC_RUNS, {"scope": "all", "injected": True}),
    ],
)
def test_closed_payload_unknown_key_is_400_naming_it(path: str, body: dict) -> None:
    """T-9: the three command payloads are closed
    (``additionalProperties: false``) — an unknown key is rejected 400 naming
    the key, and nothing is stored."""
    result = call(
        "POST", path, headers={"Idempotency-Key": "key-closed-1"}, json_body=body
    )
    _assert_tmf_error(result, 400)
    assert "injected" in result.body["message"], "the message names the offending key"


def test_unknown_interaction_type_is_400() -> None:
    """Spec: 'Invalid interaction payload is rejected' — an unknown type is a
    TMF 400 and no interaction is recorded."""
    result = call(
        "POST",
        INTERACTIONS,
        headers={"Idempotency-Key": "key-bad-type"},
        json_body={"partyExternalId": "p-3", "type": "telepathy", "content": "x"},
    )
    _assert_tmf_error(result, 400)
    listed = call("GET", INTERACTIONS)
    assert listed.body == [], "no interaction is recorded"


def test_missing_party_reference_is_400() -> None:
    """Spec: 'Invalid interaction payload is rejected' — a missing party
    reference is a TMF 400 and no interaction is recorded."""
    result = call(
        "POST",
        INTERACTIONS,
        headers={"Idempotency-Key": "key-no-party"},
        json_body={"type": "query", "content": "x"},
    )
    _assert_tmf_error(result, 400)


def test_malformed_resolution_reference_is_400_naming_it() -> None:
    """Spec: 'Invalid resolution request is rejected' — a malformed reference
    (empty external id) is a TMF 400 naming it; no result is produced."""
    result = call(
        "POST",
        RESOLVE_CONTEXT,
        headers={"Idempotency-Key": "key-malformed"},
        json_body={"billingAccount": {"externalId": "   "}},
    )
    _assert_tmf_error(result, 400)
    assert "externalId" in result.body["message"]


# --- 400: required Idempotency-Key (AGENTS.md §8.2) -------------------------


@pytest.mark.parametrize("path", [RESOLVE_CONTEXT, INTERACTIONS, SYNC_RUNS])
def test_command_without_idempotency_key_is_400(path: str) -> None:
    """AGENTS.md §8.2: the three commands require an ``Idempotency-Key`` —
    missing → 400 ``MissingIdempotencyKey``."""
    body = (
        {"billingAccount": {"externalId": "ba-77"}}
        if path == RESOLVE_CONTEXT
        else {"partyExternalId": "p-3", "type": "query", "content": "x"}
        if path == INTERACTIONS
        else {"scope": "all"}
    )
    result = call("POST", path, json_body=body)
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "MissingIdempotencyKey"


# --- 403 / 503: the scripted policy shapes ----------------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", f"{REFERENCE}/customer/customer-a", None),
        (
            "POST",
            INTERACTIONS,
            {"partyExternalId": "p-3", "type": "query", "content": "x"},
        ),
        ("POST", SYNC_RUNS, {"scope": "all"}),
    ],
)
def test_policy_deny_is_403_tmf_shape(
    method: str, path: str, body: dict | None
) -> None:
    """The contract's 403 ``Forbidden`` shape on the gated operations (the
    real-Cedar decisions are the security suite's job)."""
    set_policy(decision="EXPLICIT_DENY")
    headers = {"Idempotency-Key": "key-deny"} if body is not None else {}
    result = call(method, path, headers=headers, json_body=body)
    _assert_tmf_error(result, 403)


def test_policy_unavailable_fails_closed_503() -> None:
    """The contract's 503 ``PolicyServiceUnavailable`` shape — fail closed."""
    set_policy(raises=RuntimeError("VP timeout"))
    result = call(
        "POST",
        INTERACTIONS,
        headers={"Idempotency-Key": "key-vp-out"},
        json_body={"partyExternalId": "p-3", "type": "query", "content": "x"},
    )
    _assert_tmf_error(result, 503)
    assert result.body.get("reason") == "PolicyServiceUnavailable"


# --- 200 shapes: resolution result, paging headers, fields= -----------------


def test_resolution_result_shape() -> None:
    """Spec: 'Order intake resolves billing account' + 'Unresolvable
    references are reported, not guessed' — the result carries the resolved
    references (with system of record + lastSyncedAt) and the explicit
    unresolvable list (each with a reason)."""
    result = call(
        "POST",
        RESOLVE_CONTEXT,
        headers={"Idempotency-Key": "key-resolve-shape"},
        json_body={
            "relatedParty": [{"role": "siteContact", "externalId": "ext-party-3"}],
            "billingAccount": {"externalId": "ba-77"},
        },
    )
    assert result.status == 200
    body = result.body
    assert set(body) == {"resolved", "unresolvable"}
    resolved = body["resolved"]
    assert len(resolved) == 2
    for item in resolved:
        assert item["@type"] in {"Customer", "PartyRole", "Account"}
        assert item["systemOfRecord"] == "party-simulator"
        assert item["lastSyncedAt"]
    assert body["unresolvable"] == []


def test_collection_paging_headers_and_fields_selection() -> None:
    """Spec: 'Collection retrieval reports totals and honors field selection'
    — ``offset``/``limit`` with ``X-Total-Count`` / ``X-Result-Count`` and
    ``fields=`` selection (identity fields always survive)."""
    result = call("GET", f"{CUSTOMERS}?offset=0&limit=1&fields=name")
    assert result.status == 200
    assert result.headers["x-total-count"] == "2"
    assert result.headers["x-result-count"] == "1"
    assert len(result.body) == 1
    item = result.body[0]
    assert {"id", "href", "@type", "name"} <= set(item)
    assert "externalId" not in item, "only the selected attributes are returned"


def test_unknown_fields_attribute_is_400() -> None:
    """TMF630: an unknown ``fields=`` attribute is rejected 400."""
    result = call("GET", f"{CUSTOMERS}?fields=totallyUnknown")
    _assert_tmf_error(result, 400)
    assert "totallyUnknown" in result.body["message"]


def test_sync_run_list_and_get_shapes() -> None:
    """The sync-run ledger shapes (list + get) after a triggered run."""
    triggered = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-sync-shape"},
        json_body={"scope": "all"},
    )
    assert triggered.status == 200
    run = triggered.body
    assert run["@type"] == "SyncRun"
    assert run["trigger"] == "onDemand"
    assert run["status"] == "completed"
    listed = call("GET", SYNC_RUNS)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "1"
    fetched = call("GET", f"{SYNC_RUNS}/{run['id']}")
    assert fetched.status == 200
    assert fetched.body["id"] == run["id"]


# --- idempotent replay (spec scenarios: duplicate submissions) --------------


def test_duplicate_interaction_key_returns_the_original_result() -> None:
    """Spec: 'Duplicate interaction submission is idempotent' — the second
    submission receives the same status and body; exactly one interaction."""
    body = {
        "partyExternalId": "p-3",
        "orderId": "po-5",
        "type": "query",
        "content": "x",
    }
    first = call(
        "POST", INTERACTIONS, headers={"Idempotency-Key": "key-dup-1"}, json_body=body
    )
    assert first.status == 201
    second = call(
        "POST", INTERACTIONS, headers={"Idempotency-Key": "key-dup-1"}, json_body=body
    )
    assert second.status == 201
    assert second.body == first.body, "the original result is returned"
    listed = call("GET", f"{INTERACTIONS}?partyExternalId=p-3")
    assert len(listed.body) == 1, "exactly one interaction exists"


def test_duplicate_resolution_key_returns_the_original_result() -> None:
    """Spec: 'Duplicate async resolution with the same key returns the
    original result' (reworded per m-0336/m-0337) — the sync-REST leg of the
    shared handler: the duplicate receives the original result and performs
    no second resolution. The queue-path leg is pinned in
    ``tests/security/test_party_account_security.py::test_f_duplicate_queue_key_resolution_returns_original_result``."""
    body = {"billingAccount": {"externalId": "ba-77"}}
    first = call(
        "POST",
        RESOLVE_CONTEXT,
        headers={"Idempotency-Key": "key-dup-2"},
        json_body=body,
    )
    assert first.status == 200
    second = call(
        "POST",
        RESOLVE_CONTEXT,
        headers={"Idempotency-Key": "key-dup-2"},
        json_body=body,
    )
    assert second.status == 200
    assert second.body == first.body


def test_duplicate_trigger_key_runs_one_sync() -> None:
    """Spec: 'Duplicate refresh trigger is idempotent' — the duplicate
    receives the original record and exactly one sync run is performed."""
    first = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-dup-3"},
        json_body={"scope": "all"},
    )
    assert first.status == 200
    second = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-dup-3"},
        json_body={"scope": "all"},
    )
    assert second.status == 200
    assert second.body == first.body, "the original sync-run record is returned"
    listed = call("GET", SYNC_RUNS)
    assert listed.headers["x-total-count"] == "1", "exactly one sync run"


# --- correlation id (m-0139 lesson) -----------------------------------------


def test_malformed_correlation_id_is_substituted_never_echoed() -> None:
    """The contract declares no ``maxLength`` on ``X-Correlation-Id`` — a
    malformed value is **substituted** with a fresh id, never echoed (the
    m-0139 lesson)."""
    hostile = "bad id with spaces and 'quotes'; DROP TABLE"
    result = call("GET", CUSTOMERS, headers={"X-Correlation-Id": hostile})
    assert result.status == 200
    returned = result.headers.get("x-correlation-id", "")
    assert returned, "a correlation id is always returned"
    assert returned != hostile, "the malformed value is never echoed"
    assert "DROP TABLE" not in returned


# --- PM scoping shapes (the contract documents the 403 filter rule) ---------


def test_pm_filtering_by_unassigned_customer_is_403() -> None:
    """The contract's ``externalId``/``customerExternalId`` filter rule: a PM
    filtering by an unassigned customer is rejected 403 (the row-filter leg;
    the full scoping matrix is the security suite)."""
    from party_account_wsgi import PM_CALLER

    set_caller(PM_CALLER)
    result = call("GET", f"{CUSTOMERS}?externalId=customer-b")
    _assert_tmf_error(result, 403)


def test_admin_sees_all_customers() -> None:
    """Spec: 'Admin sees all customers' — the admin collection carries both
    customers' references."""
    result = call("GET", CUSTOMERS)
    assert result.status == 200
    names = {item["name"] for item in result.body}
    assert names == {"Acme Enterprises", "Globex Corporation"}


def test_source_outage_records_a_failed_run_and_keeps_last_known_good() -> None:
    """Spec: 'Source-of-truth failure keeps last-known-good and records the
    failure' — a source outage during an on-demand refresh returns the FAILED
    sync-run record (200 — the ledger records it), the projection is intact,
    and the next run retries (recovery)."""
    from party_account.source_client import SourceUnavailableError

    set_source(raises=SourceUnavailableError("down"))
    triggered = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-outage"},
        json_body={"scope": "all"},
    )
    assert triggered.status == 200, "a failed source returns the failed record with 200"
    run = triggered.body
    assert run["status"] == "failed"
    assert run["reason"] == "SourceOfTruthUnavailable"
    # Last-known-good intact: the customer still resolves.
    lookup = call("GET", f"{REFERENCE}/customer/customer-a")
    assert lookup.status == 200
    assert lookup.body["name"] == "Acme Enterprises"
    # Recovery: the next run (new key) succeeds once the source is back.
    set_source()
    recovered = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-recovery"},
        json_body={"scope": "all"},
    )
    assert recovered.status == 200
    assert recovered.body["status"] == "completed"


def test_on_demand_refresh_picks_up_a_renamed_customer() -> None:
    """Spec: 'On-demand refresh picks up a renamed customer' — a rename in
    the source + an on-demand refresh → the lookup returns the new name and
    the reference reports the refresh timestamp."""
    from party_account_wsgi import source_client

    source_client().customers[0]["name"] = "Acme Enterprises Renamed"
    triggered = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-rename"},
        json_body={"scope": "customer-a"},
    )
    assert triggered.status == 200
    assert triggered.body["status"] == "completed"
    lookup = call("GET", f"{REFERENCE}/customer/customer-a")
    assert lookup.status == 200
    assert lookup.body["name"] == "Acme Enterprises Renamed"
    assert lookup.body["lastSyncedAt"], "the reference reports the refresh timestamp"


def test_scheduled_sync_picks_up_a_new_customer() -> None:
    """Spec: 'Scheduled sync picks up a new customer' — a customer created in
    the source becomes resolvable through the component after a sync, and its
    reference carries the sync timestamp."""
    from party_account_wsgi import source_client

    source_client().customers.append(
        {"externalId": "customer-c", "name": "Initech", "status": "active"}
    )
    triggered = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-new-customer"},
        json_body={"scope": "all"},
    )
    assert triggered.status == 200
    lookup = call("GET", f"{REFERENCE}/customer/customer-c")
    assert lookup.status == 200
    assert lookup.body["name"] == "Initech"
    assert lookup.body["lastSyncedAt"]


def test_interaction_linked_to_order_retrievable_by_party_and_order() -> None:
    """Spec: 'Interaction is linked to an order' — the interaction is
    retrievable by party and by order, carrying type, timestamp and content."""
    recorded = call(
        "POST",
        INTERACTIONS,
        headers={"Idempotency-Key": "key-link-order"},
        json_body={
            "partyExternalId": "ext-party-3",
            "orderId": "po-5",
            "type": "query",
            "content": "Clarification requested on the site-access window.",
        },
    )
    assert recorded.status == 201
    by_party = call("GET", f"{INTERACTIONS}?partyExternalId=ext-party-3")
    assert len(by_party.body) == 1
    item = by_party.body[0]
    assert item["orderId"] == "po-5"
    assert item["type"] == "query"
    assert item["content"]
    assert item["timestamp"]
    by_order = call("GET", f"{INTERACTIONS}?orderId=po-5")
    assert len(by_order.body) == 1
    assert by_order.body[0]["id"] == item["id"]


def test_non_admin_cannot_trigger_a_refresh() -> None:
    """Spec: 'Non-admin cannot trigger a refresh' — the PM trigger is 403 and
    no sync run is started (scripted deny; the real-Cedar decision is the
    security suite's job)."""
    from party_account_wsgi import PM_CALLER

    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    result = call(
        "POST",
        SYNC_RUNS,
        headers={"Idempotency-Key": "key-pm-trigger"},
        json_body={"scope": "all"},
    )
    _assert_tmf_error(result, 403)
    listed = call("GET", SYNC_RUNS)
    assert listed.headers["x-total-count"] == "0", "no sync run is started"


def test_caller_without_recording_permission_is_forbidden() -> None:
    """Spec: 'Caller without recording permission is forbidden' — the PM
    recording is 403 and no interaction is recorded (scripted deny; the
    real-Cedar decision is the security suite's job)."""
    from party_account_wsgi import PM_CALLER

    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    result = call(
        "POST",
        INTERACTIONS,
        headers={"Idempotency-Key": "key-pm-record"},
        json_body={"partyExternalId": "p-3", "type": "query", "content": "x"},
    )
    _assert_tmf_error(result, 403)
    listed = call("GET", INTERACTIONS)
    assert listed.body == [], "no interaction is recorded"


def test_staleness_is_detectable() -> None:
    """Spec: 'Staleness is detectable' — every reference reports its
    ``lastSyncedAt`` timestamp."""
    for path in (CUSTOMERS, PARTY_ROLES, ACCOUNTS):
        result = call("GET", path)
        assert result.status == 200
        for item in result.body:
            assert item.get("lastSyncedAt"), f"{path} item lacks lastSyncedAt"


def test_resolve_reference_by_external_id_shapes() -> None:
    """Spec: 'Resolve a customer / billing account / party role by external
    id' — each returns the reference with id, name and the system of record."""
    customer = call("GET", f"{REFERENCE}/customer/customer-a")
    assert customer.status == 200
    assert customer.body["@type"] == "Customer"
    assert customer.body["name"] == "Acme Enterprises"
    assert customer.body["externalId"][0]["owner"] == "party-simulator"

    account = call("GET", f"{REFERENCE}/account/ba-77")
    assert account.status == 200
    assert account.body["@type"] == "Account"
    assert account.body["name"] == "Acme Enterprises — Billing"

    role = call("GET", f"{REFERENCE}/partyRole/ext-party-3")
    assert role.status == 200
    assert role.body["@type"] == "PartyRole"
    assert role.body["name"] == "Site Contact — Acme HQ"


def test_unresolved_references_reported_not_guessed() -> None:
    """Spec: 'Unresolvable references are reported, not guessed' — both the
    unresolvable billing account and the unresolvable related party are
    listed with a reason each; nothing is resolved for them."""
    result = call(
        "POST",
        RESOLVE_CONTEXT,
        headers={"Idempotency-Key": "key-unresolvable"},
        json_body={
            "relatedParty": [
                {"role": "siteContact", "externalId": "ext-party-missing"}
            ],
            "billingAccount": {"externalId": "ba-missing"},
        },
    )
    assert result.status == 200
    assert result.body["resolved"] == []
    unresolvable = result.body["unresolvable"]
    assert len(unresolvable) == 2
    reasons = {item["reason"] for item in unresolvable}
    assert reasons <= {"notFound", "ambiguous"}
    assert all(item["reason"] == "notFound" for item in unresolvable)
    # No partial context: the projection is unchanged (no rows invented).
    customers = call("GET", CUSTOMERS)
    assert customers.headers["x-total-count"] == "2"


# ---------------------------------------------------------------------------
# Coverage basis (add-user-groups party-account 1.0.1 / task 8.2)
# ---------------------------------------------------------------------------


def _customer_id(external_id: str) -> str:
    """The internal id of a seeded customer reference (admin read)."""
    listed = call("GET", CUSTOMERS)
    assert listed.status == 200
    for item in listed.body:
        identifiers = item.get("externalId") or []
        if any(identifier.get("id") == external_id for identifier in identifiers):
            return str(item["id"])
    raise AssertionError(f"customer {external_id} not seeded")


def test_group_membership_grants_customer_party_role_and_account_on_next_request() -> None:
    """Spec: 'Group membership grants customer and party data on the next
    request' — pm-2 with no direct assignment is a member of g-1 covering
    customer-b; each collection returns only customer-b's references."""
    with caller_injection():
        seed_group_coverage(
            "g-1",
            members=["pm-two-contract-sub"],
            covered_customers=["customer-b"],
        )
        set_caller(GROUP_PM_CALLER)
        expected = {
            CUSTOMERS: "Globex Corporation",
            PARTY_ROLES: "Site Contact — Globex HQ",
            ACCOUNTS: "Globex Corporation — Billing",
        }
        for path, name in expected.items():
            result = call("GET", path)
            assert result.status == 200, result.body
            assert [item["name"] for item in result.body] == [name]
            assert result.headers["x-total-count"] == "1"
            assert "Acme" not in str(result.body)
            assert "customer-a" not in str(result.body)


def test_direct_party_read_outside_group_coverage_is_403() -> None:
    """Spec: 'Direct party read outside group coverage is forbidden' — a
    customer reference outside the group coverage (customer-a) is refused 403
    with no item data; the covered customer-b read is 200."""
    with caller_injection():
        customer_a_id = _customer_id("customer-a")
        customer_b_id = _customer_id("customer-b")
        seed_group_coverage(
            "g-1",
            members=["pm-two-contract-sub"],
            covered_customers=["customer-b"],
        )
        set_caller(GROUP_PM_CALLER)
        forbidden = call("GET", f"{CUSTOMERS}/{customer_a_id}")
        _assert_tmf_error(forbidden, 403)
        assert "Acme" not in str(forbidden.body)
        assert "customer-a" not in str(forbidden.body)
        allowed = call("GET", f"{CUSTOMERS}/{customer_b_id}")
        assert allowed.status == 200, allowed.body
        assert allowed.body["name"] == "Globex Corporation"


def test_leaving_a_group_revokes_party_data_on_the_next_request() -> None:
    """Spec: 'Leaving a group revokes party data on the next request' — after
    the membership is removed the collection returns no customer-b reference
    and the direct read is 403."""
    with caller_injection():
        customer_b_id = _customer_id("customer-b")
        seed_group_coverage(
            "g-1",
            members=["pm-two-contract-sub"],
            covered_customers=["customer-b"],
        )
        set_caller(GROUP_PM_CALLER)
        before = call("GET", CUSTOMERS)
        assert before.status == 200
        assert before.headers["x-total-count"] == "1"

        remove_group_member("g-1", "pm-two-contract-sub")
        after = call("GET", CUSTOMERS)
        assert after.status == 200
        assert after.body == []
        assert after.headers["x-total-count"] == "0"
        direct = call("GET", f"{CUSTOMERS}/{customer_b_id}")
        _assert_tmf_error(direct, 403)
        assert "Globex" not in str(direct.body)


def test_group_coverage_extends_program_manager_supervised_union_for_party_data() -> None:
    """Spec: 'Group coverage extends a program manager's supervised union for
    party data' — pgm-1 (programManager only) oversees pm-two, a group member
    with no direct assignment covering customer-b; the customer collection
    returns customer-b's reference only."""
    with caller_injection():
        seed_group_coverage(
            "g-1",
            members=["pm-two-contract-sub"],
            covered_customers=["customer-b"],
        )
        seed_program_assignment("pgm-contract-sub", "pm-two-contract-sub")
        set_caller(PGM_CALLER)
        result = call("GET", CUSTOMERS)
        assert result.status == 200, result.body
        assert [item["name"] for item in result.body] == ["Globex Corporation"]
        assert result.headers["x-total-count"] == "1"


def test_order_party_context_resolution_follows_group_coverage() -> None:
    """Spec: 'Order party-context resolution follows group coverage' — pm-2
    (group-covered customer-b) resolves ext-party-8 (customer-b) and reports
    ext-party-3 (customer-a) unresolvable."""
    with caller_injection():
        seed_group_coverage(
            "g-1",
            members=["pm-two-contract-sub"],
            covered_customers=["customer-b"],
        )
        set_caller(GROUP_PM_CALLER)
        result = call(
            "POST",
            RESOLVE_CONTEXT,
            headers={"Idempotency-Key": "key-resolve-group-coverage"},
            json_body={
                "relatedParty": [
                    {"role": "siteContact", "externalId": "ext-party-8"},
                    {"role": "siteContact", "externalId": "ext-party-3"},
                ]
            },
        )
        assert result.status == 200, result.body
        resolved = result.body["resolved"]
        assert [item["externalId"] for item in resolved] == ["ext-party-8"]
        unresolvable = result.body["unresolvable"]
        assert len(unresolvable) == 1
        assert unresolvable[0]["reference"]["externalId"] == "ext-party-3"
        assert "ext-party-3" in str(unresolvable)

        account_result = call(
            "POST",
            RESOLVE_CONTEXT,
            headers={"Idempotency-Key": "key-resolve-group-coverage-account"},
            json_body={
                "billingAccount": {"externalId": "ba-88"},
                "relatedParty": [],
            },
        )
        assert account_result.status == 200, account_result.body
        assert [item["externalId"] for item in account_result.body["resolved"]] == [
            "ba-88"
        ]
